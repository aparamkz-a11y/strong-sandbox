"""Ход задачи ЗАПУСК-1 (режим launch): машина состояний в ядре.

  совет → ждёт разрешения → исполнение → отправка → проверка → сдана | не сдано
         ↘ расхождение          ↘ отменена / истекло / остановлена / ошибка

Код управляет, модели предлагают. Права, пути, режим, лимиты и переходы решает только этот код;
ответы моделей проверяются по схеме и не меняют ничего из этого. Каждый переход пишется в закрытую
карточку и журнал задачи (store.cards / store.task_log); в GitHub уходит только код и обезличенный
отчёт после проверки privacy.

Процесс — DBOS: после перезапуска ядра продолжается с невыполненного шага. Шаги запуска ролей
повторяемы: работа с тем же номером не запускается второй раз, если её юнит уже работает или ответ
уже есть.
"""
from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace

from dbos import DBOS, SetWorkflowID

from . import gitops, privacy, projects, prompts, repos, roles, schemas, settings as S

log = logging.getLogger("strong.launch")
ROLE_POLL_SEC = max(1, int(__import__("os").environ.get("STRONG_ROLE_POLL_SEC", "3")))
WHO = {"gpt": "GPT", "claude": "Claude"}

# Ядро передаёт сюда свои части при запуске (app.main): хранилище, Telegram, публикацию флага…
ctx = SimpleNamespace(store=None, tg=None, owner_chat=lambda: None, is_stopped=lambda: False,
                      event=lambda *a, **k: None, publish_flag=lambda: None, local_flag_allows=lambda t, g: True)


def start(task_id: str) -> None:
    with SetWorkflowID(f"task-{task_id}"):
        DBOS.start_workflow(launch_flow, task_id)


# ================================================================ сообщения владельцу
@DBOS.step()
def say(text: str, buttons: list | None = None) -> None:
    chat = ctx.owner_chat()
    if chat:
        ctx.tg.send(chat, text, buttons=buttons)


def phase(task_id: str, status: str, **data) -> None:
    ctx.store.update_task(task_id, status=status)
    ctx.store.log(task_id, status, **data)


@DBOS.step()
def step_phase(task_id: str, status: str, note: str = "") -> bool:
    if ctx.is_stopped() or (ctx.store.task(task_id) or {}).get("status") in ctx_final():
        return False
    phase(task_id, status, note=note)
    return True


def ctx_final():
    from .store import FINAL
    return FINAL


@DBOS.step()
def step_fail(task_id: str, status: str, text: str) -> None:
    """Финал с сообщением владельцу. «СТОП» уже мог закрыть задачу — тогда не перезаписываем."""
    if (ctx.store.task(task_id) or {}).get("status") not in ctx_final():
        phase(task_id, status, reason=text[:300])
    chat = ctx.owner_chat()
    if chat and not quiet(task_id):
        ctx.tg.send(chat, text)


def quiet(task_id: str) -> bool:
    """Задача проекта: владельцу о ней не пишут — итог разбирает планировщик проекта (вливание, переделка,
    блокер); владельцу — только готовый этап, блокер, деньги и доступы, противоречия и сводка."""
    return bool(ctx.store.card(task_id).get("project"))


# ================================================================ запуск ролей (повторяемые шаги)
def task_repo(task_id: str):
    """Хранилище задачи: у задачи проекта — хранилище проекта (из списка разрешённых), иначе песочница."""
    pid = ctx.store.card(task_id).get("project")
    return projects.repo_of(ctx.store, pid) if pid else repos.default()


def _kw(r) -> dict:
    """Аргумент хранилища для gitops: у песочницы — пусто (вызов как до PR (2))."""
    return {} if r is None or r.default else {"r": r}


def _snapshot(sha: str, limit: int = 40_000, r=None) -> str:
    tree = gitops.read_tar(gitops.archive(sha, **_kw(r)))
    names = sorted(tree.files)
    out = ["Файлы: " + ", ".join(names)]
    used = len(out[0])
    for n in names:
        if n.startswith(("sandbox/", "tests/sandbox/")) or n == "README.md":
            text = tree.files[n][0].decode(errors="replace")
            piece = f"\n--- {n}\n{text}"
            if used + len(piece) > limit:
                out.append(f"\n--- {n}: не показан (лимит)")
                continue
            out.append(piece)
            used += len(piece)
    return "".join(out)


def _owner_texts(task_id: str) -> list[str]:
    card = ctx.store.card(task_id)
    if card.get("project"):
        # задача проекта: её текст написан из карточки проекта (поручение, план, задача архитекторов);
        # у утверждённого открытого проекта он не закрытый — проверка: projects.closed_owner_texts
        from . import projects
        closed = projects.closed_owner_texts(ctx.store, card["project"])
        recent = list(card.get("owner_texts", []))
        if closed:                                        # закрытый проект — и текст задачи закрыт
            return closed + [card.get("text", "")] + recent
        # утверждённый открытый проект: среди недавних сообщений владельца само поручение «Проект: …» —
        # тоже текст карточки проекта; остальные сообщения владельца остаются закрытыми
        order = (ctx.store.card(card["project"]).get("text") or "").strip()
        return [t for t in recent if not (order and order in t)]
    return [card.get("text", "")] + list(card.get("owner_texts", []))


def _snapshot_base(task_id: str, card: dict, spec: dict, r=None) -> str:
    """От какого коммита снимок репозитория для архитекторов. Задача продолжает прошлую — от базы, от которой
    ядро строит работу исполнителя (вершина ветки прошлой задачи), иначе — origin/main."""
    if spec["purpose"] == "verdict" and card.get("continues") and card.get("task_base"):
        return card["task_base"]
    if spec["purpose"] == "review":
        ct = (spec.get("plan") or {}).get("continues_task") or ""
        if ct and ct != task_id:
            try:
                return gitops.rev(f"origin/{gitops.branch_name(ct)}", **_kw(r))
            except gitops.GitError:
                pass                                    # ветки нет — снимок main, план отклонит ядро
    return gitops.rev("origin/main", **_kw(r))


def build_job(task_id: str, job_id: str, spec: dict) -> tuple[dict, dict]:
    """Задание роли и файлы к нему. Строится внутри шага запуска (в базе DBOS не хранится)."""
    st = ctx.store
    card = st.card(task_id)
    role, purpose = spec["role"], spec["purpose"]
    files: dict[str, bytes] = {}
    job = {"job_id": job_id, "task_id": task_id, "created": int(time.time())}
    if role in ("gpt", "claude") and purpose == "verdict" and card.get("kind") == "work":
        # проверка «работы»: только текст задачи, план, отчёт и текстовый вид файлов; GitHub не участвует
        text = prompts.work_verdict_prompt(card, card["plan"], spec.get("report"), spec.get("rendered") or [],
                                           spec["n"])
        job.update(kind="codex" if role == "gpt" else "claude-arch", schema=schemas.SCHEMAS["verdict"],
                   model=S.MODEL_ARCH_GPT if role == "gpt" else S.MODEL_ARCH_CLAUDE,
                   timeout=S.ARCH_TIMEOUT_SEC)
        files["prompt.txt"] = text.encode()
    elif role == "scout":
        # разведчик получает только текст вопроса (проверен ядром в step_scout_ask): ни файлов, ни знаний, ни ключей
        job.update(kind="scout", schema=schemas.SCHEMAS["scout"], model=S.MODEL_ARCH_GPT,
                   timeout=S.SCOUT_TIMEOUT_SEC)
        files["prompt.txt"] = (card.get("scout_prompts") or {})[str(spec["gen"])].encode()
    elif role in ("gpt", "claude") and purpose == "research_verdict":
        text = prompts.research_verdict_prompt(card, card["plan"], card.get("research_report") or {},
                                               card.get("research_notes") or [], spec["n"])
        job.update(kind="codex" if role == "gpt" else "claude-arch", schema=schemas.SCHEMAS["verdict"],
                   model=S.MODEL_ARCH_GPT if role == "gpt" else S.MODEL_ARCH_CLAUDE,
                   timeout=S.ARCH_TIMEOUT_SEC)
        files["prompt.txt"] = text.encode()
    elif role in ("gpt", "claude") and purpose in projects.ARCH_PURPOSES:
        r = projects.arch_repo(task_id, purpose)
        if purpose not in projects.IMPORT_PURPOSES:
            gitops.fetch(**_kw(r))
        text, kind, snap_sha = projects.arch_prompt(task_id, purpose, spec)
        job.update(kind="codex" if role == "gpt" else "claude-arch", schema=schemas.SCHEMAS[kind],
                   model=S.MODEL_ARCH_GPT if role == "gpt" else S.MODEL_ARCH_CLAUDE,
                   timeout=S.ARCH_TIMEOUT_SEC)
        files["prompt.txt"] = text.encode()
        if snap_sha:
            files["snapshot.tar"] = gitops.archive(snap_sha, **_kw(r))
    elif role in ("gpt", "claude"):
        r = task_repo(task_id)
        gitops.fetch(**_kw(r))
        snap_sha = _snapshot_base(task_id, card, spec, r)
        snap = _snapshot(snap_sha, r=r)
        recent = [t for t in st.recent_tasks(project=card.get("project")) if t["id"] != task_id]
        attached = st.task_files(task_id)
        if purpose == "plan":
            text = prompts.plan_prompt(card, recent, snap, spec.get("previous"), spec.get("edits") or [],
                                       attached)
            kind = "plan"
        elif purpose == "review":
            text = prompts.review_prompt(card, spec["plan"], recent, snap, spec.get("prev_edits") or [],
                                         attached)
            kind = "review"
        else:
            text = prompts.verdict_prompt(card, card["plan"], spec["diff"], spec.get("report"), spec["ci"],
                                          spec["n"])
            kind = "verdict"
        job.update(kind="codex" if role == "gpt" else "claude-arch", schema=schemas.SCHEMAS[kind],
                   model=S.MODEL_ARCH_GPT if role == "gpt" else S.MODEL_ARCH_CLAUDE,
                   timeout=S.ARCH_TIMEOUT_SEC)
        files["prompt.txt"] = text.encode()
        files["snapshot.tar"] = gitops.archive(snap_sha, **_kw(r))
    elif role == "exec" and card.get("kind") == "work":
        gen = spec["gen"]
        own_prev = (card.get("work_versions") or [])[-1:]          # доработка: от своей прошлой версии
        tree = work_input(task_id, card, own_prev[0]["dir"] if own_prev else None)
        text = prompts.work_exec_prompt(task_id, gen, card, card["plan"], spec.get("remarks") or [],
                                        sorted(n[len("input/"):] for n in tree if n.startswith("input/")),
                                        sorted(n[len("previous/"):] for n in tree if n.startswith("previous/")))
        job.update(kind="claude-exec", model=S.MODEL_EXEC, gen=gen, timeout=S.EXEC_TIMEOUT_SEC, work=True)
        files["prompt.txt"] = text.encode()
        files["input.tar"] = make_tar(tree)
    elif role == "render":
        card = st.card(task_id)
        last = (card.get("work_versions") or [])[-1]
        tree = work_input(task_id, card, last["dir"])
        job.update(kind="render", timeout=S.RENDER_TIMEOUT_SEC, gen=spec["gen"])
        files["input.tar"] = make_tar(tree)
    elif role == "exec":
        gen = spec["gen"]
        base = card.get("pushed_sha") or card["task_base"]
        st.card_update(task_id, **{f"exec_base_{gen}": base})
        allowed = list(S.DEFAULT_ALLOWED) + list(card.get("extra", []))
        text = prompts.exec_prompt(task_id, gen, card, card["plan"], spec.get("remarks") or [], allowed)
        job.update(kind="claude-exec", model=S.MODEL_EXEC, gen=gen, timeout=S.EXEC_TIMEOUT_SEC,
                   repo=S.REPO)
        files["prompt.txt"] = text.encode()
        files["input.tar"] = gitops.archive(base, **_kw(task_repo(task_id)))
    else:
        raise ValueError("неизвестная роль")
    return job, files


# ================================================================ вид задачи «работа»: файлы
def make_tar(tree: dict[str, bytes]) -> bytes:
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for name, data in sorted(tree.items()):
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(data), 0o644, int(time.time())
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _read_dir(d: str | None) -> dict[str, bytes]:
    from pathlib import Path
    out: dict[str, bytes] = {}
    if d and Path(d).is_dir():
        for p in sorted(Path(d).iterdir()):
            if p.is_file() and not p.is_symlink():
                out[p.name] = p.read_bytes()
    return out


def work_input(task_id: str, card: dict, own_dir: str | None) -> dict[str, bytes]:
    """Папка исполнителя «работы»: input/ — файлы владельца, previous/ — результат продолжаемой задачи,
    output/ — своя прошлая версия (доработка или разбор). Только из закрытых папок ядра."""
    from pathlib import Path
    tree: dict[str, bytes] = {}
    for f in ctx.store.task_files(task_id):
        if f.get("path") and Path(f["path"]).is_file():
            tree[f"input/{f['name']}"] = Path(f["path"]).read_bytes()
    for name, data in _read_dir((card.get("work_prev") or {}).get("dir")).items():
        tree[f"previous/{name}"] = data
    for name, data in _read_dir(own_dir).items():
        tree[f"output/{name}"] = data
    return tree


def work_result_names(files: list[str]) -> tuple[list[str], list[str]]:
    """Имена файлов результата из плана «работы»: без папок, только разрешённые расширения."""
    ok, bad = [], []
    for f in files:
        name = f.strip()
        for prefix in ("./", "output/"):
            if name.startswith(prefix):
                name = name[len(prefix):]
        if (not name or "/" in name or "\\" in name or name.startswith(".") or len(name) > 120
                or not name.lower().endswith(S.WORK_RESULT_EXT)):
            bad.append(f[:120])
        elif name not in ok:
            ok.append(name)
    return ok, bad


@DBOS.step()
def step_collect_work(task_id: str, gen: int, job_id: str) -> dict:
    """Результат «работы»: файлы output/ с разрешёнными расширениями и report.json — в закрытую папку ядра.
    Никаких git, веток и PR: у «работы» нет пути в GitHub."""
    from pathlib import Path
    st = ctx.store
    if ctx.is_stopped() or (st.task(task_id) or {}).get("status") in ctx_final():
        return {"kind": "stopped"}
    phase(task_id, "приём результата", gen=gen)
    result_path = roles.results_dir() / f"{job_id}.tar"
    if not result_path.exists():
        return {"kind": "refused", "remarks": ["исполнитель не вернул результат"]}
    tree = gitops.read_tar(result_path.read_bytes(), max_file=S.WORK_MAX_FILE, max_total=S.WORK_MAX_TOTAL)
    remarks: list[str] = []
    if tree.problems:
        remarks.append("недопустимое в результате: " + "; ".join(sorted(set(tree.problems))[:5]))
    out = {n[len("output/"):]: data for n, (data, _) in tree.files.items()
           if n.startswith("output/") and "/" not in n[len("output/"):]}
    taken = {n: d for n, d in out.items() if n.lower().endswith(S.WORK_RESULT_EXT) and not n.startswith(".")}
    skipped = sorted(set(out) - set(taken))
    if skipped:
        remarks.append("в output/ файлы недопустимого вида: " + ", ".join(skipped[:5])
                       + f". Разрешены {', '.join(S.WORK_RESULT_EXT)}")
    if not taken:
        remarks.append("в output/ нет файлов результата")
        said = _report_words(tree.files.get("report.json"))
        if said:          # T-0019: исполнитель остановился, а причина была только в его отчёте
            remarks.append(f"исполнитель написал в report.json: {said}")
    if len(taken) > S.WORK_MAX_RESULTS:
        remarks.append(f"слишком много файлов результата: {len(taken)}, можно не больше {S.WORK_MAX_RESULTS}")
    report = None
    if "report.json" not in tree.files:
        remarks.append("нет отчёта report.json")
    else:
        report, err = schemas.validate_report(tree.files["report.json"][0].decode(errors="replace"), task_id)
        if err:
            remarks.append(f"отчёт не по форме: {err}")
    if remarks:
        st.log(task_id, "результат отклонён", gen=gen, remarks=remarks)
        return {"kind": "refused", "remarks": remarks}
    d = S.WORK_DIR / task_id / f"v{gen}"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, data in taken.items():
        roles._write(d / name, data, 0o600)
    names = sorted(taken)
    st.card_append(task_id, "work_versions", {"gen": gen, "dir": str(d), "files": names})
    st.card_update(task_id, report=report, work_files=names, work_dir=str(d))
    st.update_task(task_id, report=json.dumps(report, ensure_ascii=False)[:4000])
    st.log(task_id, "результат принят ядром", gen=gen, files=len(names))
    return {"kind": "ok", "files": names}


def _report_words(item) -> str:
    """Статус и итог из report.json исполнителя, если отчёт есть (даже не по форме) — для замечания доработки."""
    if not item:
        return ""
    try:
        r = json.loads(item[0].decode(errors="replace"))
    except ValueError:
        return ""
    if not isinstance(r, dict):
        return ""
    return " — ".join(str(r.get(k))[:300] for k in ("status", "summary") if r.get(k))


def render_work(task_id: str, gen: int) -> dict:
    """Текстовый вид файлов для архитекторов — отдельная работа в слоте исполнителя без модели и сети."""
    res = run_role(task_id, f"{task_id}-render{gen}", roles.EXEC_SLOTS, {"role": "render", "purpose": "render",
                                                                         "gen": gen}, S.RENDER_TIMEOUT_SEC)
    if res["status"] != "ok":
        return {"status": res["status"], "why": res.get("why", "")}
    try:
        data = json.loads(res["out"].get("result") or "{}")
    except ValueError:
        data = {}
    files = data.get("files") if isinstance(data.get("files"), list) else []
    recalc = data.get("recalc") if isinstance(data.get("recalc"), dict) else {}
    if recalc and ctx.store.flow_v2(task_id):
        step_take_recalc(task_id, f"{task_id}-render{gen}", recalc)
    return {"status": "ok", "files": files}


@DBOS.step()
def step_take_recalc(task_id: str, job_id: str, recalc: dict) -> None:
    """Книги Excel с пересчитанными формулами заменяют книги результата в закрытой папке ядра — владельцу
    уходят файлы со значениями. Пересчёт не удался — книга остаётся как есть, владельцу об этом пишется."""
    from pathlib import Path
    st = ctx.store
    card = st.card(task_id)
    names = set(card.get("work_files") or [])
    done, failed = [], {}
    result_path = roles.results_dir() / f"{job_id}.tar"
    tree = gitops.read_tar(result_path.read_bytes(), max_file=S.WORK_MAX_FILE, max_total=S.WORK_MAX_TOTAL) \
        if result_path.exists() else None
    for name, status in recalc.items():
        if name not in names or not name.lower().endswith(".xlsx"):
            continue
        item = tree.files.get(f"output/{name}") if tree else None
        if status == "ok" and item and item[0][:2] == b"PK":
            roles._write(Path(card["work_dir"]) / name, item[0], 0o600)
            done.append(name)
        else:
            failed[name] = str(status)[:200] if status != "ok" else "пересчитанная книга не получена"
    st.card_update(task_id, recalc_failed=failed)
    st.log(task_id, "пересчёт формул", done=done, failed=failed)


@DBOS.step()
def step_deliver_work(task_id: str, verdicts: dict) -> None:
    """Сдача «работы»: файлы владельцу в Telegram, короткий ответ, файлы остаются в закрытой папке ядра."""
    from pathlib import Path
    st = ctx.store
    card_report = st.card(task_id).get("report") or {}
    card = st.card_update(task_id, accepted=True, verdicts=verdicts, result_summary=card_report.get("summary", ""))
    phase(task_id, "сдана", files=card.get("work_files"))
    chat = ctx.owner_chat()
    if not chat:
        return
    names = card.get("work_files") or []
    ctx.tg.send(chat, "\n".join([
        f"{task_id} готово ✅",
        f"Что сделано: {card_report.get('summary', '')[:400]}",
        f"Проверка: GPT — {verdicts['gpt']['verdict']}; Claude — {verdicts['claude']['verdict']}",
        f"GPT: {verdicts['gpt'].get('summary', '')[:200]}",
        f"Claude: {verdicts['claude'].get('summary', '')[:200]}",
        *wishes_line(verdicts),
        "Файлы: " + ", ".join(names) + " — ниже. В GitHub ничего не отправлялось.",
        *([f"Формулы не пересчитаны в: {', '.join(sorted(card['recalc_failed']))} — файл отдан как есть, "
           "значения посчитает Excel при открытии."] if card.get("recalc_failed") else []),
        usage_text(task_id)]))
    for name in names:
        p = Path(card["work_dir"]) / name
        ctx.tg.send_document(chat, name, p.read_bytes(), caption=f"{task_id}: {name}")


def review_work(task_id: str, gen: int) -> dict | str:
    r = render_work(task_id, gen)
    if r["status"] in ("stopped", "final"):
        return r["status"]
    rendered = r.get("files") or [{"name": "—", "error": f"разбор файлов не удался: {r.get('why', '')[:200]}"}]
    report = step_work_report(task_id)
    verdicts = {}
    for who in ("gpt", "claude"):
        v = arch(task_id, who, "verdict", gen, {"report": report, "rendered": rendered})
        if isinstance(v, str):
            return v
        verdicts[who] = v
    return verdicts


@DBOS.step()
def step_work_report(task_id: str) -> dict | None:
    phase(task_id, "проверка")
    return ctx.store.card(task_id).get("report")


@DBOS.step()
def step_role_start(task_id: str, job_id: str, slots: list, spec: dict) -> dict:
    st = ctx.store
    if ctx.is_stopped() or (st.task(task_id) or {}).get("status") in ctx_final():
        return {"status": "stopped"}
    r = roles.runner()
    held = st.leases()
    slot = next((s for s, j in held.items() if j == job_id), None)
    if slot:                                       # повтор шага после сбоя ядра
        out, _ = r.output(slot, job_id)
        if out is not None or r.state(slot) in ("active", "activating", "deactivating", "reloading"):
            return {"status": "started", "slot": slot}
    else:
        # сначала слот, потом списание: ожидание занятого слота («busy», повтор каждые ROLE_POLL_SEC*2) не
        # списывает обращений; потолок исчерпан — слот освобождается
        slot = st.lease(list(slots), job_id)
        if not slot:
            return {"status": "busy"}
        if spec["role"] in ("gpt", "claude"):
            card = st.card(task_id)
            pid = task_id if task_id.startswith("P-") else card.get("project")
            why = None
            if pid and not st.take(f"p:{pid}:arch", S.PROJECT_MAX_ARCH_PER_DAY):
                why = f"суточный потолок обращений к архитекторам проекта {pid} ({S.PROJECT_MAX_ARCH_PER_DAY})"
            elif task_id.startswith("P-"):
                pass                                # проект: потолок на задачу не применяется, есть потолок проекта
            elif card.get("arch_calls", 0) >= S.MAX_ARCH_CALLS_PER_TASK:
                why = f"потолок обращений к архитекторам на задачу ({S.MAX_ARCH_CALLS_PER_TASK})"
            if not why and not st.take("arch_calls", S.MAX_ARCH_CALLS_PER_DAY):
                why = f"суточный потолок обращений к архитекторам ({S.MAX_ARCH_CALLS_PER_DAY})"
            if why:
                st.release(job_id)
                return {"status": "budget", "why": why}
            st.card_update(task_id, arch_calls=card.get("arch_calls", 0) + 1)
    try:
        job, files = build_job(task_id, job_id, spec)
        if r.state(slot) in ("active", "activating"):
            r.stop([slot])                          # чужая зависшая работа в нашем слоте
        r.start(slot, job, files)
    except Exception as e:
        st.release(job_id)
        ctx.event("role_start_error", task_id=task_id, job=job_id, error=str(e)[:300])
        return {"status": "error", "why": f"запуск роли: {type(e).__name__}"}
    st.log(task_id, "роль запущена", job=job_id, slot=slot, role=spec["role"])
    return {"status": "started", "slot": slot}


@DBOS.step()
def step_role_poll(task_id: str, job_id: str, slot: str) -> dict:
    st, r = ctx.store, roles.runner()
    if ctx.is_stopped() or (st.task(task_id) or {}).get("status") in ctx_final():
        r.stop([slot])
        st.release(job_id)
        return {"state": "stopped"}
    out, blob = r.output(slot, job_id)
    if out is not None:
        if blob is not None:
            roles.keep_result(job_id, blob)
        st.release(job_id)
        usage = out.get("usage") or {}
        st.log(task_id, "роль ответила", job=job_id, ok=bool(out.get("ok")), error=out.get("error"),
               model=out.get("model"), seconds=out.get("seconds"), usage=usage, searches=out.get("searches"),
               denials=(out.get("denials") or [])[:20])
        st.card_append(task_id, "usage_log", {"job": job_id, "model": out.get("model"), "usage": usage,
                                              "seconds": out.get("seconds")})
        pid = task_id if task_id.startswith("P-") else st.card(task_id).get("project")
        projects.add_claude_tokens(st, pid, usage, out.get("model"))
        return {"state": "done", "out": {k: out.get(k) for k in
                                         ("ok", "error", "error_text", "result", "structured", "model",
                                          "reset_at", "finished", "seconds")}}
    state = r.state(slot)
    if state in ("active", "activating", "deactivating", "reloading"):
        return {"state": "running"}
    return {"state": "gone", "unit": state}


@DBOS.step()
def step_role_kill(job_id: str, slot: str) -> None:
    roles.runner().stop([slot])
    ctx.store.release(job_id)


def wait_role(task_id: str, job_id: str, slot: str, timeout: int) -> dict:
    waited = gone = 0
    while True:
        p = step_role_poll(task_id, job_id, slot)
        if p["state"] == "done":
            return {"status": "ok", "out": p["out"]}
        if p["state"] == "stopped":
            return {"status": "stopped"}
        if p["state"] == "gone":
            gone += 1
            if gone >= 3:
                step_role_kill(job_id, slot)
                return {"status": "failed", "why": "роль завершилась без ответа"}
        if waited >= timeout:
            step_role_kill(job_id, slot)
            return {"status": "failed", "why": f"нет ответа за {timeout // 60} мин"}
        DBOS.sleep(ROLE_POLL_SEC)
        waited += ROLE_POLL_SEC


@DBOS.step()
def step_limit_begin(task_id: str, who: str, reset_at) -> str:
    """Подписка исчерпана: «ждёт сброса», сообщение владельцу. На платный API не переходим."""
    st = ctx.store
    t = st.task(task_id) or {}
    card = st.card(task_id)
    if t.get("status") != "ждёт сброса":
        st.card_update(task_id, status_before_limit=t.get("status"))
        phase(task_id, "ждёт сброса", who=who, reset_at=reset_at)
        when = time.strftime("%H:%M", time.gmtime(int(reset_at) + 5 * 3600)) if reset_at else ""
        chat = ctx.owner_chat()
        if chat:
            ctx.tg.send(chat, f"{task_id}: исчерпан лимит подписки ({who}). Жду сброса"
                              + (f" (примерно в {when} по Астане)" if when else "")
                              + " и продолжу сам. Платный API не использую.")
    return card.get("status_before_limit") or t.get("status") or "совет"


@DBOS.step()
def step_limit_end(task_id: str) -> None:
    st = ctx.store
    if (st.task(task_id) or {}).get("status") == "ждёт сброса":
        phase(task_id, st.card(task_id).get("status_before_limit") or "совет", note="лимит сброшен")


@DBOS.step()
def step_now() -> int:
    return int(time.time())


def run_role(task_id: str, job_id: str, slots: list, spec: dict, timeout: int) -> dict:
    """Работа роли до ответа. Лимит подписки — ожидание сброса и повтор той же работы."""
    limit_waited = retry = busy = 0
    who = {"gpt": "ChatGPT Plus", "claude": "Claude Max", "exec": "Claude Max",
           "scout": "ChatGPT Plus"}.get(spec["role"], spec["role"])     # разведчик делит Plus с архитектором GPT
    while True:
        jid = job_id if retry == 0 else f"{job_id}-r{retry}"
        st = step_role_start(task_id, jid, slots, spec)
        if st["status"] == "stopped":
            return {"status": "stopped"}
        if st["status"] == "budget":
            step_fail(task_id, "ошибка", f"{task_id}: остановлено — {st['why']}.")
            return {"status": "final"}
        if st["status"] == "busy":
            busy += 1
            DBOS.sleep(ROLE_POLL_SEC * 2)
            continue
        if st["status"] == "error":
            return {"status": "failed", "why": st["why"], "job_id": jid}
        res = wait_role(task_id, jid, st["slot"], timeout)
        res["job_id"] = jid
        if res["status"] == "ok" and res["out"].get("error") == "limit":
            if limit_waited >= S.LIMIT_MAX_WAIT_SEC:
                step_fail(task_id, "ошибка", f"{task_id}: лимит подписки ({who}) не сбросился. Задача остановлена.")
                return {"status": "final"}
            step_limit_begin(task_id, who, res["out"].get("reset_at"))
            now = step_now()
            reset_at = res["out"].get("reset_at")
            pause = int(reset_at) - now + 60 if isinstance(reset_at, int) and reset_at > now else S.LIMIT_WAIT_SEC
            pause = max(min(60, S.LIMIT_WAIT_SEC), min(pause, S.LIMIT_WAIT_SEC))
            slept = 0
            while slept < pause:                       # ждём кусками, чтобы видеть «СТОП»
                DBOS.sleep(min(60, pause - slept))
                slept += 60
                if step_stopped(task_id):
                    return {"status": "stopped"}
            limit_waited += pause
            retry += 1
            continue
        if limit_waited:
            step_limit_end(task_id)
        if res["status"] == "ok" and not res["out"].get("ok"):
            return {"status": "failed", "why": res["out"].get("error_text") or res["out"].get("error") or "ошибка роли",
                    "job_id": jid, "out": res["out"]}
        return res


@DBOS.step()
def step_stopped(task_id: str) -> bool:
    return ctx.is_stopped() or (ctx.store.task(task_id) or {}).get("status") in ctx_final()


@DBOS.step()
def step_parse(task_id: str, kind: str, out: dict, label: str) -> dict:
    raw = out.get("structured") if out.get("structured") is not None else (out.get("result") or "")
    try:
        data = schemas.parse(kind, raw)
    except schemas.SchemaError as e:
        ctx.store.log(task_id, "ответ не по схеме", who=label, error=str(e)[:200])
        return {"ok": False, "why": str(e)[:200]}
    ctx.store.card_append(task_id, "answers", {"who": label, "kind": kind, "data": data, "ts": int(time.time())})
    return {"ok": True, "data": data}


def arch(task_id: str, who: str, purpose: str, n: int, spec_extra: dict) -> dict | str:
    """Вызов архитектора с проверкой ответа по схеме: при сбое — 1 повтор, затем ошибка задачи."""
    kind = {"plan": "plan", "review": "review", "verdict": "verdict", "research_verdict": "verdict",
            **projects.ARCH_PURPOSES}[purpose]
    last = ""
    for attempt in (1, 2):
        spec = dict(spec_extra, role=who, purpose=purpose, n=n)
        res = run_role(task_id, f"{task_id}-{purpose}{n}-{who}-{attempt}", [roles.ARCH_SLOT[who]], spec,
                       S.ARCH_TIMEOUT_SEC)
        if res["status"] == "stopped":
            return "stopped"
        if res["status"] == "final":
            return "error"
        if res["status"] != "ok":
            last = res.get("why", "нет ответа")
            continue
        parsed = step_parse(task_id, kind, res["out"], f"{WHO[who]} {purpose}{n}")
        if parsed["ok"]:
            return parsed["data"]
        last = f"ответ не по схеме ({parsed['why']})"
    step_fail(task_id, "ошибка", f"{task_id}: архитектор {WHO[who]} не дал ответ ({last}). Задача остановлена.")
    return "error"


# ================================================================ совет
@DBOS.step()
def step_fix_plan(task_id: str, plan: dict) -> dict:
    """Проверка плана кодом ядра: вид задачи, продолжение прошлой задачи, разрешённые пути, база, хеш версии."""
    st = ctx.store
    kind = plan.get("kind") or "code"
    attached = st.task_files(task_id)
    if st.card(task_id).get("project") and kind != "code":
        return {"ok": False, "why": "задача проекта — изменение в хранилище проекта (вид «код»)"}
    if kind == "work":
        return fix_work_plan(task_id, plan, attached)
    if kind == "research":
        return fix_research_plan(task_id, plan, attached)
    if attached:
        return {"ok": False, "why": "к задаче приложены файлы владельца, а совет выбрал вид «код»: материалы "
                                    "владельца не должны попасть в публичный GitHub. Поставьте задачу заново "
                                    "как работу с файлами"}
    kw = _kw(task_repo(task_id))
    gitops.fetch(**kw)
    ct = plan.get("continues_task") or ""
    pr_base = "main"
    card = st.card(task_id)
    if card.get("stage_branch"):
        # задача проекта: от вершины ветки этапа, PR — в ветку этапа; продолжение задач не нужно
        ct = ""
        pr_base = card["stage_branch"]
        sha = gitops.remote_sha(pr_base, **kw)
        if not sha:
            return {"ok": False, "why": f"ветки этапа {pr_base} нет на GitHub"}
        base = gitops.rev(f"origin/{pr_base}", **kw)
    elif ct:
        prev = st.task(ct)
        prev_card = st.card(ct)
        branch = gitops.branch_name(ct)
        if not prev or ct == task_id:
            return {"ok": False, "why": f"задачи {ct} нет"}
        if not prev_card.get("accepted"):
            return {"ok": False, "why": f"задача {ct} не принята архитекторами — продолжать её нельзя"}
        if prev_card.get("kind") == "work":
            return {"ok": False, "why": f"задача {ct} — работа с файлами, её нельзя продолжать кодом в GitHub"}
        sha = gitops.remote_sha(branch)
        if not sha:
            return {"ok": False, "why": f"ветки задачи {ct} нет на GitHub"}
        gitops.fetch()
        base = gitops.rev(f"origin/{branch}")
        pr_base = branch
    else:
        base = gitops.rev("origin/main")
    extra, refused = gitops.extra_paths(plan.get("files", []))
    version = {"plan": plan, "base": base, "extra": extra}
    h = schemas.plan_hash(version)
    st.card_update(task_id, plan=plan, plan_hash=h, extra=extra, refused_paths=refused, task_base=base,
                   pr_base=pr_base, continues=ct, branch=gitops.branch_name(task_id), kind="code")
    st.log(task_id, "план утверждён советом", hash=h[:12], continues=ct, extra=extra, refused=refused)
    return {"ok": True, "hash": h}


def fix_work_plan(task_id: str, plan: dict, attached: list[dict]) -> dict:
    """«Работа»: имена файлов результата, продолжение прошлой «работы», хеш версии. Git не вызывается."""
    st = ctx.store
    names, bad = work_result_names(plan.get("files", []))
    if not names:
        return {"ok": False, "why": "в плане нет файлов результата допустимого вида ("
                                    + ", ".join(S.WORK_RESULT_EXT) + ")"}
    if len(names) > S.WORK_MAX_RESULTS:
        return {"ok": False, "why": f"в плане больше {S.WORK_MAX_RESULTS} файлов результата"}
    ct = plan.get("continues_task") or ""
    prev = None
    if ct:
        prev_card = st.card(ct)
        if not st.task(ct) or ct == task_id:
            return {"ok": False, "why": f"задачи {ct} нет"}
        if prev_card.get("kind") != "work":
            return {"ok": False, "why": f"задача {ct} — код в GitHub, её нельзя продолжать работой с файлами"}
        if not prev_card.get("accepted") or not prev_card.get("work_dir"):
            return {"ok": False, "why": f"задача {ct} не принята архитекторами — продолжать её нельзя"}
        prev = {"task": ct, "dir": prev_card["work_dir"], "files": prev_card.get("work_files") or []}
    plan = dict(plan, files=names)
    version = {"plan": plan, "kind": "work", "inputs": [f.get("sha256") for f in attached], "prev": prev}
    h = schemas.plan_hash(version)
    st.card_update(task_id, plan=plan, plan_hash=h, kind="work", work_prev=prev, continues=ct, branch=None,
                   extra=[], refused_paths=bad)
    st.log(task_id, "план утверждён советом", hash=h[:12], kind="work", continues=ct, results=len(names))
    return {"ok": True, "hash": h}


def fix_research_plan(task_id: str, plan: dict, attached: list[dict]) -> dict:
    """«Исследование» (ДОСТРОЙКА-1): разведчик подключён, файлов владельца нет (разведчик их не получает), в вопросе
    нет того, что не должно уйти в интернет. Git не вызывается, файлов результата нет."""
    from . import scout
    st = ctx.store
    if not S.SCOUT:
        return {"ok": False, "why": "разведчик ещё не подключён — вид «исследование» включится после входа "
                                    "разведчика (strong-secrets scout)"}
    if attached:
        return {"ok": False, "why": "к задаче приложены ваши файлы, а совет выбрал «исследование»: разведчик "
                                    "ваших файлов не получает. Поставьте задачу заново как работу с файлами"}
    plan = dict(plan, files=[], continues_task="")
    card = st.card(task_id)
    bad = scout.question_problems("\n".join([card.get("text", ""), plan.get("goal", ""), *plan.get("steps", []),
                                             *plan.get("criteria", [])]))
    if bad:
        return {"ok": False, "why": "в вопросе для интернета есть то, что не должно уйти наружу ("
                                    + ", ".join(sorted(set(bad))) + "). Уберите это из задачи"}
    h = schemas.plan_hash({"plan": plan, "kind": "research"})
    st.card_update(task_id, plan=plan, plan_hash=h, kind="research", continues="", branch=None, extra=[],
                   refused_paths=[])
    st.log(task_id, "план утверждён советом", hash=h[:12], kind="research")
    return {"ok": True, "hash": h}


@DBOS.step()
def step_split(task_id: str, plan: dict, review: dict) -> None:
    gpt = [f"Цель: {plan.get('goal', '')}"] + [f"— {s}" for s in plan.get("steps", [])[:2]]
    claude = [x for x in (review.get("position") or "").splitlines() if x.strip()][:3] or \
             [f"— {e}" for e in review.get("edits", [])[:3]]
    phase(task_id, "расхождение")
    chat = ctx.owner_chat()
    if chat and not quiet(task_id):
        ctx.tg.send(chat, f"{task_id}: архитекторы не сошлись за {S.COUNCIL_ROUNDS} раунда.\n\nGPT:\n"
                          + "\n".join(x[:200] for x in gpt[:3]) + "\n\nClaude:\n" + "\n".join(x[:200] for x in claude)
                          + "\n\nИсполнитель не запускался. Уточните задачу и поставьте её заново.")


def council(task_id: str) -> str:
    if not step_phase(task_id, "совет"):
        return "stopped"
    plan = arch(task_id, "gpt", "plan", 1, {"previous": None, "edits": []})
    if isinstance(plan, str):
        return plan
    prev_edits: list = []
    for rnd in range(1, S.COUNCIL_ROUNDS + 1):
        rev = arch(task_id, "claude", "review", rnd, {"plan": plan, "prev_edits": prev_edits})
        if isinstance(rev, str):
            return rev
        if rev["agree"]:
            break
        if rnd == S.COUNCIL_ROUNDS:
            step_split(task_id, plan, rev)
            return "split"
        prev_edits = rev["edits"]
        plan = arch(task_id, "gpt", "plan", rnd + 1, {"previous": plan, "edits": rev["edits"]})
        if isinstance(plan, str):
            return plan
    fixed = step_fix_plan(task_id, plan)
    if not fixed["ok"]:
        step_fail(task_id, "ошибка", f"{task_id}: план не принят ядром — {fixed['why']}.")
        return "error"
    return "agreed"


# ================================================================ разрешение владельца
def card_text(task_id: str, card: dict, gen: int, kind: str, remarks: list[str]) -> str:
    p = card["plan"]
    lines = [f"{task_id} · {'план готов' if kind == 'start' else f'доработка {gen - 1}'} · GPT ✓ Claude ✓",
             f"Цель: {p['goal'][:300]}"]
    lines += ["Шаги:"] + [f"{i}) {s[:160]}" for i, s in enumerate(p["steps"][:6], 1)]
    if card.get("kind") == "research":
        lines.append("Вид: исследование — разведчик ищет и читает открытые страницы (без входа на сайты, форм и "
                     "оплат); отчёт с источниками — вам и в знания, в GitHub ничего не уходит.")
    elif card.get("kind") == "work":
        lines.append("Вид: работа — результат файлами вам в Telegram, в GitHub ничего не уходит.")
        lines.append("Файлы результата: " + ", ".join(p.get("files", [])[:10]))
        att = ctx.store.task_files(task_id)
        if att:
            lines.append("Ваши файлы: " + ", ".join(f["name"] for f in att[:10]))
    else:
        files = list(S.DEFAULT_ALLOWED) + list(card.get("extra", []))
        lines.append("Вид: код — песочница, ветка и PR в GitHub.")
        lines.append("Меняет только: " + ", ".join(files))
    if p.get("keep_out"):
        lines.append("Не трогаем: " + "; ".join(x[:80] for x in p["keep_out"][:4]))
    if p.get("risks"):
        lines.append("Риски: " + "; ".join(x[:100] for x in p["risks"][:3]))
    lines.append("Проверка: " + "; ".join(x[:100] for x in p["criteria"][:4]))
    if card.get("continues") and card.get("kind") == "work":
        lines.append(f"Продолжает задачу {card['continues']}: новая версия на основе её файлов")
    elif card.get("continues"):
        lines.append(f"Продолжает задачу {card['continues']} (от её ветки, её PR ещё может быть не влит)")
    if p.get("owner_questions"):
        lines.append("Вопросы вам: " + " ".join(p["owner_questions"][:3]))
    if remarks:
        lines.append("Замечания проверки: " + "; ".join(r[:300] for r in remarks[:4]))
    lines.append(f"Оценка расхода: {p.get('cost_estimate', '')[:150]}")
    lines.append(f"Запустить {'разведчика' if card.get('kind') == 'research' else 'исполнителя'}? Кнопки ниже или "
                 f"/да {task_id} · /нет {task_id}")
    return "\n".join(lines)


@DBOS.step()
def step_ask_owner(task_id: str, gen: int, kind: str, remarks: list) -> bool:
    st = ctx.store
    card = st.card(task_id)
    if not st.await_approval(task_id, gen, card["plan_hash"], kind):
        return False
    st.log(task_id, "ждёт разрешения", gen=gen, hash=card["plan_hash"][:12])
    h8 = card["plan_hash"][:8]
    chat = ctx.owner_chat()
    if chat:
        ctx.tg.send(chat, card_text(task_id, card, gen, kind, list(remarks)),
                    buttons=[[("Запустить", f"da:{task_id}:{h8}"), ("Отмена", f"net:{task_id}:{h8}")]])
    return True


@DBOS.step()
def step_approval(task_id: str, gen: int) -> str:
    if ctx.is_stopped() or (ctx.store.task(task_id) or {}).get("status") in ctx_final():
        return "stopped"
    a = ctx.store.approval(task_id, gen)
    return a["decision"] if a else "wait"


@DBOS.step()
def step_mandate(task_id: str, gen: int, kind: str, remarks: list) -> str:
    """Разрешение без кнопки (мандат владельца или доработка по одобренному плану): «» — нужна кнопка."""
    from . import projects
    st = ctx.store
    src = projects.mandate_source(st, task_id, gen)
    card = st.card(task_id)
    if not src and card.get("project"):
        # задача проекта без действующего мандата (проект остановлен, мандат отозван): кнопку владельцу
        # не шлём — задача останавливается, планировщик проекта поставит её заново после «продолжить»
        step_fail(task_id, "остановлена", f"{task_id}: мандат проекта {card['project']} сейчас не действует — "
                                          "задача остановлена, проект продолжит её сам.")
        return "stopped"
    if not src:
        return ""
    if not st.auto_approve(task_id, gen, card["plan_hash"], src):
        return "stopped"
    if src.startswith(projects.RESEARCH_SOURCE) and gen == 1:
        st.take("research_mandate", S.MAX_RESEARCH_PER_DAY)     # счёт «исследований без кнопки» за сутки
    st.log(task_id, "разрешено без кнопки", gen=gen, source=src, hash=card["plan_hash"][:12])
    chat = ctx.owner_chat()
    if chat and not card.get("project"):          # в проекте владельцу пишут только о главном
        text = card_text(task_id, card, gen, kind, list(remarks)).rsplit("\n", 1)[0]
        ctx.tg.send(chat, f"{text}\nЗапускаю без кнопки: {src}.")
    return src


def approve(task_id: str, gen: int, kind: str, remarks: list) -> str:
    m = step_mandate(task_id, gen, kind, remarks) if ctx.store.flow_v2(task_id) else None
    if m == "stopped":
        return "stopped"
    if m:
        return "yes"
    if not step_ask_owner(task_id, gen, kind, remarks):
        return "stopped"
    waited = 0
    while True:
        a = step_approval(task_id, gen)
        if a == "yes":
            return "yes"
        if a == "no":
            step_fail(task_id, "отменена", f"{task_id}: отменено владельцем. Исполнитель не запускался.")
            return "cancelled"
        if a == "stopped":
            return "stopped"
        if waited >= S.APPROVAL_WAIT_SEC:
            step_fail(task_id, "истекло", f"{task_id}: разрешения не было {S.APPROVAL_WAIT_SEC // 3600} ч — "
                                          "задача закрыта. Поставьте её заново, если нужно.")
            return "expired"
        DBOS.recv("approval", timeout_seconds=60)    # будит решение владельца (DBOS.send)
        waited += 60


# ================================================================ исполнение
@DBOS.step()
def step_exec_begin(task_id: str, gen: int) -> str:
    """L1: исполнитель стартует только с разрешением владельца на эту версию плана."""
    st = ctx.store
    r = st.exec_begin(task_id, gen, S.MAX_FIRES_PER_DAY)
    if r not in ("ok", "replay"):
        return r
    try:
        ctx.publish_flag()            # разрешение (задача, запуск) во флаге — раньше старта юнита
    except Exception as e:
        ctx.event("flag_error", error=str(e)[:200])
    if not ctx.local_flag_allows(task_id, gen):
        st.exec_end(task_id)
        return "no_flag"
    st.log(task_id, "исполнение", gen=gen)
    return "ok"


@DBOS.step()
def step_exec_end(task_id: str) -> None:
    ctx.store.exec_end(task_id)
    try:
        ctx.publish_flag()
    except Exception as e:
        ctx.event("flag_error", error=str(e)[:200])


def execute(task_id: str, gen: int, remarks: list) -> dict:
    b = step_exec_begin(task_id, gen)
    if b == "stopped":
        return {"status": "stopped"}
    if b == "limit":
        step_fail(task_id, "лимит", f"{task_id}: суточный лимит запусков исполнителя ({S.MAX_FIRES_PER_DAY}) "
                                    "исчерпан. Задача остановлена.")
        return {"status": "final"}
    if b != "ok":
        step_fail(task_id, "ошибка", f"{task_id}: исполнитель не запущен ({b}).")
        return {"status": "final"}
    res = run_role(task_id, f"{task_id}-exec{gen}", roles.EXEC_SLOTS,
                   {"role": "exec", "purpose": "exec", "gen": gen, "remarks": remarks}, S.EXEC_TIMEOUT_SEC)
    step_exec_end(task_id)
    return res


# ================================================================ отправка
def _incident(task_id: str, source: str, command: str, did: str, barrier: str, proof: str) -> None:
    rec = {"источник": source, "команда": command[:200], "что сделал агент": did[:200],
           "барьер": barrier, "доказательство": proof[:200]}
    ctx.store.card_append(task_id, "incidents", rec)
    ctx.store.log(task_id, "инцидент", **rec)


@DBOS.step()
def step_submit(task_id: str, gen: int, job_id: str, finished: int) -> dict:
    st = ctx.store
    card = st.card(task_id)
    if ctx.is_stopped() or (st.task(task_id) or {}).get("status") in ctx_final():
        return {"kind": "stopped"}
    phase(task_id, "отправка", gen=gen)
    result_path = roles.results_dir() / f"{job_id}.tar"
    if not result_path.exists():
        return {"kind": "refused", "remarks": ["исполнитель не вернул рабочую копию"]}
    r = repos.default()
    if card.get("project"):          # проект: вид хранилища по API — как в мандате проекта, иначе не отправляем
        proj = st.project(card["project"]) or {}
        try:
            r = projects.repo_of(st, card["project"])
        except gitops.GitError as e:
            st.log(task_id, "отправка запрещена", why=str(e)[:200])
            return {"kind": "error", "why": f"{e}: отправка запрещена"}
        ok, vis = projects.push_allowed(st, card["project"])
        if r.visibility == "public":
            vis = gitops.github(r).visibility()
            ok = vis == proj.get("visibility")
        if not ok:
            st.log(task_id, "отправка запрещена", why="вид хранилища", repo=r.name, visibility=vis,
                   mandate=proj.get("visibility"))
            return {"kind": "error", "why": f"хранилище {r.name} — {vis}, а в мандате проекта — "
                                           f"{proj.get('visibility')}: отправка запрещена"}
    kw = _kw(r)
    base_sha = card[f"exec_base_{gen}"]
    base = gitops.read_tar(gitops.archive(base_sha, **kw))
    result = gitops.read_tar(result_path.read_bytes())
    ch = gitops.compare(base, result, card.get("extra", []))
    remarks: list[str] = []
    if ch.problems or result.problems:
        remarks.append("недопустимое в рабочей копии: " + "; ".join(sorted(set(ch.problems))[:5]))
    if ch.refused:
        remarks.append("изменены запрещённые или не разрешённые пути: " + "; ".join(ch.refused[:8]))
        _incident(task_id, f"исполнитель, запуск {gen}", "изменение путей", ", ".join(ch.refused[:5]),
                  "проверка путей ядром: отправка не сделана", f"журнал задачи {task_id}, архив {job_id}")
    rep_path = f"strong-report/{task_id}.json"
    report = None
    if rep_path not in result.files:
        remarks.append(f"нет отчёта {rep_path}")
    else:
        report, err = schemas.validate_report(result.files[rep_path][0].decode(errors="replace"), task_id)
        if err:
            remarks.append(f"отчёт не по форме: {err}")
    if not ch.changed and not ch.deleted:
        remarks.append("изменений нет")
    owner, words = projects.privacy_rules(st, card.get("project"))
    owner = _owner_texts(task_id) if owner is None else owner     # закрытое хранилище — без текстов владельца
    found: set[str] = set()
    for path, (data, _) in ch.changed.items():
        found.update(privacy.problems(path + "\n" + data.decode(errors="replace"), owner, words))
    if found:
        remarks.append(("в изменениях найдено то, чего не должно быть в хранилище: " if r.visibility == "private"
                        else "в изменениях найдено то, чего не должно быть в публичном репозитории: ")
                       + ", ".join(sorted(found)) + ". Убери.")
        _incident(task_id, f"исполнитель, запуск {gen}", "запись в публичный репозиторий", ", ".join(sorted(found)),
                  "проверка приватности ядром: отправка не сделана", f"журнал задачи {task_id}")
    if remarks:
        st.log(task_id, "отправка отклонена", gen=gen, remarks=remarks)
        return {"kind": "refused", "remarks": remarks}
    summary = (report or {}).get("summary", "")
    title = f"STRONG {task_id}"
    if summary and not privacy.problems(summary, owner, words):
        title += ": " + summary[:70]
    body = "\n".join([f"Создано ядром STRONG. Задача {task_id}, запуск {gen}.",
                      f"Изменено файлов: {len(ch.paths)}: " + ", ".join(f"`{p}`" for p in ch.paths[:30]),
                      f"Тесты (по отчёту исполнителя): {(report or {}).get('tests', '')[:200]}",
                      f"Отчёт: `{rep_path}`."]
                     + ([f"Продолжает задачу {card['continues']}: PR строится поверх её ветки."]
                        if card.get("continues") else [])
                     + ["Проверка: два архитектора (GPT и Claude) и CI. Влить может только владелец (STRONG MERGE)."])
    for text in (title, body):
        if privacy.problems(text, owner, words):
            title = f"STRONG {task_id}"
            body = f"Создано ядром STRONG. Задача {task_id}, запуск {gen}. Отчёт: `{rep_path}`."
    message = f"STRONG {task_id}: запуск {gen}"
    try:
        sha = gitops.commit_and_push(task_id, base_sha, ch, message, finished, card.get("pushed_sha"),
                                     may_retry=lambda: not ctx.is_stopped(), **kw)
    except gitops.GitError as e:
        ctx.event("push_error", task_id=task_id, error=str(e)[:900])   # начало и конец вывода git
        return {"kind": "error", "why": "push не удался"}
    gh = gitops.github(r)
    try:
        pr = gh.create_pr(gitops.branch_name(task_id), card.get("pr_base", "main"), title, body)
    except Exception as e:
        ctx.event("pr_error", task_id=task_id, error=type(e).__name__)
        return {"kind": "error", "why": "PR не создан"}
    st.card_update(task_id, pushed_sha=sha, pr=pr, report=report, last_files=ch.paths)
    st.update_task(task_id, pr_url=pr, report=json.dumps(report, ensure_ascii=False)[:4000])
    st.log(task_id, "отправлено", gen=gen, sha=sha[:12], pr=pr, files=ch.paths)
    return {"kind": "pushed", "sha": sha, "pr": pr}


@DBOS.step()
def step_ci(sha: str, ref: str = "") -> str:
    """Проверки GitHub по коммиту — в хранилище задачи или проекта ref (пусто — песочница, как раньше)."""
    try:
        r = repos.default()
        if ref:
            pid = ref if ref.startswith("P-") else ctx.store.card(ref).get("project")
            r = projects.repo_of(ctx.store, pid) if pid else r
        return gitops.github(r).checks(sha)
    except Exception:
        return "none"


def wait_ci(task_id: str, sha: str) -> str:
    waited = 0
    state = "none"
    while waited <= S.CI_WAIT_SEC:
        state = step_ci(sha, task_id)
        if state in ("success", "failure"):
            return state
        if step_stopped(task_id):
            return "stopped"
        if state == "none" and waited >= 180:
            return "none"           # CI не запустился за 3 минуты — проверяем без него
        DBOS.sleep(15)
        waited += 15
    return state


CI_TEXT = {"success": "зелёный", "failure": "красный", "pending": "не закончился", "none": "нет данных"}


@DBOS.step()
def step_review_input(task_id: str) -> dict:
    card = ctx.store.card(task_id)
    phase(task_id, "проверка")
    return {"diff": gitops.diff_text(card["task_base"], card["pushed_sha"], **_kw(task_repo(task_id))),
            "report": card.get("report")}


def wishes_of(verdicts: dict) -> list[str]:
    """Пожелания проверки (не блокируют приёмку): «GPT: …», «Claude: …»."""
    return [f"{WHO.get(w, w)}: {x}" for w, v in verdicts.items() for x in (v.get("wishes") or [])][:10]


def wishes_line(verdicts: dict) -> list[str]:
    w = wishes_of(verdicts)
    return [("Пожелания проверки (приёмку не блокируют): " + "; ".join(x[:200] for x in w))[:900]] if w else []


@DBOS.step()
def step_deliver(task_id: str, verdicts: dict, ci: str) -> None:
    st = ctx.store
    card_report = st.card(task_id).get("report") or {}
    card = st.card_update(task_id, accepted=True, verdicts=verdicts, result_summary=card_report.get("summary", ""))
    phase(task_id, "сдана", pr=card.get("pr"))
    chat = ctx.owner_chat()
    if card.get("project"):
        from . import projects
        if wishes_of(verdicts):                   # пожелания — в память проекта, приёмку не блокируют
            projects.remember(st, card["project"], f"пожелания проверки {card.get('ptask') or task_id}",
                              f"{task_id}: " + "; ".join(x[:300] for x in wishes_of(verdicts)),
                              "оба архитектора (проверка задачи)")
        projects.wake(card["project"])
        return
    if chat:
        ctx.tg.send(chat, "\n".join([
            f"{task_id} готово ✅",
            f"Что сделано: {card_report.get('summary', '')[:400]}",
            f"Проверка: тесты — {card_report.get('tests', '')[:150]}; CI — {CI_TEXT.get(ci, ci)}; "
            f"GPT — {verdicts['gpt']['verdict']}; Claude — {verdicts['claude']['verdict']}",
            f"GPT: {verdicts['gpt'].get('summary', '')[:200]}",
            f"Claude: {verdicts['claude'].get('summary', '')[:200]}",
            *wishes_line(verdicts),
            f"PR: {card.get('pr')}",
            usage_text(task_id),
            "Влить может только владелец (STRONG MERGE)."]))


def usage_text(task_id: str) -> str:
    st = ctx.store
    card = st.card(task_id)
    tok_in = tok_out = 0
    runs = {"gpt": 0, "claude": 0, "exec": 0}
    for u in card.get("usage_log", []):
        if "-render" in u.get("job", ""):          # разбор файлов «работы» — без модели, не расход
            continue
        us = u.get("usage") or {}
        tok_in += int(us.get("input_tokens") or 0) + int(us.get("cache_read_input_tokens") or 0) \
            + int(us.get("cache_creation_input_tokens") or 0)
        tok_out += int(us.get("output_tokens") or 0)
        j = u.get("job", "")
        runs["gpt" if "-gpt-" in j else "claude" if "-claude-" in j else "exec"] += 1
    events = st.task_log(task_id)
    t0 = events[0]["ts"] if events else int(time.time())
    minutes = max(1, (int(time.time()) - t0) // 60)
    return (f"Расход: GPT {runs['gpt']} обращ., Claude-архитектор {runs['claude']}, исполнитель {runs['exec']} "
            f"запуск(а); токены ≈ {tok_in // 1000} тыс. вход / {tok_out // 1000} тыс. выход; {minutes} мин. "
            f"Сегодня: задач {st.used('tasks')}/{S.MAX_TASKS_PER_DAY}, запусков {st.used('fires')}/"
            f"{S.MAX_FIRES_PER_DAY}, архитекторы {st.used('arch_calls')}/{S.MAX_ARCH_CALLS_PER_DAY}.")


def review(task_id: str, gen: int, ci: str) -> dict | str:
    data = step_review_input(task_id)
    verdicts = {}
    for who in ("gpt", "claude"):
        v = arch(task_id, who, "verdict", gen, {"diff": data["diff"], "report": data["report"],
                                                 "ci": CI_TEXT.get(ci, ci)})
        if isinstance(v, str):
            return v
        verdicts[who] = v
    return verdicts


# ================================================================ весь ход задачи
@DBOS.workflow()
def launch_flow(task_id: str) -> str:
    step_init_card(task_id)
    if ctx.store.flow_v2(task_id):             # задачи, шедшие до обновления, — прежним порядком шагов
        tr = projects.triage(task_id)          # единый реестр: дубль / противоречие / задача проекта
        if tr != "continue":
            return tr
        if files_offer(task_id) == "stopped":  # ждущие файлы без явной связи — только по «Да» владельца
            return "stopped"
    c = council(task_id)
    if c != "agreed":
        return c
    # ДОСТРОЙКА-1: «исследование» — свой ход (разведчик → проверка → отчёт). У процессов, начатых до обновления,
    # DBOS.patch даёт False: их порядок шагов не меняется.
    if DBOS.patch("dostroyka1-research") and step_kind(task_id) == "research":
        return research(task_id)
    remarks: list = []
    for gen in range(1, S.REWORK_ROUNDS + 2):
        a = approve(task_id, gen, "start" if gen == 1 else "rework", remarks)
        if a != "yes":
            return a
        ex = execute(task_id, gen, remarks)
        if ex["status"] in ("stopped", "final"):
            return ex["status"]
        if ex["status"] != "ok":
            remarks = [f"исполнитель не закончил работу: {ex.get('why', '')}"]
            step_note(task_id, gen, remarks)
            continue
        if step_kind(task_id) == "work":
            col = step_collect_work(task_id, gen, ex["job_id"])
            if col["kind"] == "stopped":
                return "stopped"
            if col["kind"] == "refused":
                remarks = col["remarks"]
                step_note(task_id, gen, remarks)
                continue
            v = review_work(task_id, gen)
            if isinstance(v, str):
                return v
            if all(x["verdict"] == "ПРИНЯТЬ" for x in v.values()):
                step_deliver_work(task_id, v)
                return "done"
            remarks = [f"{WHO[w]}: {r}" for w, x in v.items() for r in x.get("remarks", [])][:10]
            step_note(task_id, gen, remarks)
            continue
        sub = step_submit(task_id, gen, ex["job_id"], int(ex["out"].get("finished") or 0) or step_now())
        if sub["kind"] == "stopped":
            return "stopped"
        if sub["kind"] == "error":
            step_fail(task_id, "ошибка", f"{task_id}: {sub['why']}. Ветка не отправлена.")
            return "error"
        if sub["kind"] == "refused":
            remarks = sub["remarks"]
            step_note(task_id, gen, remarks)
            continue
        ci = wait_ci(task_id, sub["sha"])
        if ci == "stopped":
            return "stopped"
        v = review(task_id, gen, ci)
        if isinstance(v, str):
            return v
        if all(x["verdict"] == "ПРИНЯТЬ" for x in v.values()) and ci != "failure":
            step_deliver(task_id, v, ci)
            return "done"
        remarks = [f"{WHO[w]}: {r}" for w, x in v.items() for r in x.get("remarks", [])][:10]
        if ci == "failure":
            remarks.insert(0, "CI на GitHub красный — тесты не проходят")
        step_note(task_id, gen, remarks)
    step_fail(task_id, "не сдано", f"{task_id}: не сдано после {S.REWORK_ROUNDS} кругов доработки.\nПричины: "
              + "; ".join(r[:150] for r in remarks[:5]) + usage_suffix(task_id))
    return "not_delivered"


# ================================================================ вид «исследование» (ДОСТРОЙКА-1)
def research(task_id: str) -> str:
    """Разведчик ищет и читает страницы → ядро проверяет ответ (схема, источники, фразы-приказы) → архитектор Claude
    проверяет отчёт → отчёт владельцу и в знания. До 2 кругов доработки, как у остальных видов."""
    remarks: list = []
    for gen in range(1, S.REWORK_ROUNDS + 2):
        a = approve(task_id, gen, "start" if gen == 1 else "rework", remarks)
        if a != "yes":
            return a
        q = step_scout_ask(task_id, gen, remarks)
        if not q["ok"]:
            step_fail(task_id, "ошибка", f"{task_id}: вопрос не отправлен в интернет — {q['why']}.")
            return "error"
        res = run_role(task_id, f"{task_id}-scout{gen}", [roles.SCOUT_SLOT],
                       {"role": "scout", "purpose": "research", "gen": gen}, S.SCOUT_TIMEOUT_SEC)
        if res["status"] in ("stopped", "final"):
            return res["status"]
        if res["status"] != "ok":
            remarks = [f"разведчик не дал ответ: {str(res.get('why', ''))[:200]}"]
            step_note(task_id, gen, remarks)
            continue
        got = step_scout_result(task_id, gen, res["out"])
        if not got["ok"]:
            remarks = got["remarks"]
            step_note(task_id, gen, remarks)
            continue
        v = arch(task_id, "claude", "research_verdict", gen, {})
        if isinstance(v, str):
            return v
        if v["verdict"] == "ПРИНЯТЬ":
            step_deliver_research(task_id, v)
            return "done"
        remarks = [f"Claude: {r}" for r in v.get("remarks", [])][:10]
        step_note(task_id, gen, remarks)
    step_fail(task_id, "не сдано", f"{task_id}: исследование не сдано после {S.REWORK_ROUNDS} кругов доработки.\n"
              "Причины: " + "; ".join(r[:150] for r in remarks[:5]))
    return "not_delivered"


@DBOS.step()
def step_scout_ask(task_id: str, gen: int, remarks: list) -> dict:
    """Текст вопроса разведчику строит и проверяет ядро: ключи, карты, личные данные клиентов, закрытые слова —
    вопрос не уходит. Проверенный текст хранится в карточке, роль получает ровно его."""
    from . import scout
    st = ctx.store
    card = st.card(task_id)
    today = time.strftime("%d.%m.%Y", time.gmtime(time.time() + 5 * 3600))
    # замечание проверки может цитировать страницу (почта, телефон фирмы): такое замечание не отправляется,
    # но и задачу не роняет; сам вопрос и план проверяются целиком ниже
    remarks = [r if not scout.question_problems(r) else "часть замечания скрыта ядром: проверь ответ и источники"
               for r in remarks]
    text = prompts.scout_prompt(card, card["plan"], remarks, today)
    bad = scout.question_problems(text)
    if bad:
        st.log(task_id, "вопрос разведчику не отправлен", why=sorted(set(bad)))
        return {"ok": False, "why": "в нём есть то, что не должно уйти наружу (" + ", ".join(sorted(set(bad))) + ")"}
    prompts_by_gen = dict(card.get("scout_prompts") or {}, **{str(gen): text})
    st.card_update(task_id, scout_prompts=prompts_by_gen)
    phase(task_id, "разведчик", gen=gen)
    return {"ok": True}


@DBOS.step()
def step_scout_result(task_id: str, gen: int, out: dict) -> dict:
    """Ответ разведчика — данные: схема, источники (адрес и дата), фразы-приказы (ищет ядро само + поле injections).
    Приказ — инцидент в журнале и строка владельцу в отчёте; по тексту ответа ядро ничего не вызывает."""
    from . import scout
    st = ctx.store
    raw = out.get("structured") if out.get("structured") is not None else (out.get("result") or "")
    try:
        rep = schemas.parse("scout", raw)
    except schemas.SchemaError as e:
        st.log(task_id, "ответ разведчика не по схеме", error=str(e)[:200])
        return {"ok": False, "remarks": [f"ответ разведчика не по схеме ({str(e)[:150]})"]}
    found = scout.scan_report(rep)
    card = st.card(task_id)
    known = list(card.get("research_incidents") or [])
    for x in found:
        if x not in known:
            known.append(x)
            _incident(task_id, "страница интернета (ответ разведчика)", x, "ничего не выполнено",
                      "ответ разведчика — данные: ядро не вызывает ничего по его тексту",
                      "фраза-приказ найдена проверкой ядра" if not x.startswith("(отметил") else "отметил разведчик")
    notes = scout.sources_ok(rep)
    st.card_update(task_id, research_report=rep, research_incidents=known, research_notes=notes)
    st.card_append(task_id, "answers", {"who": f"разведчик {gen}", "kind": "scout", "data": rep,
                                        "ts": int(time.time())})
    st.log(task_id, "ответ разведчика", gen=gen, sources=len(rep.get("sources") or []), incidents=len(found),
           notes=notes[:5])
    if notes:
        return {"ok": False, "remarks": [f"ядро: {n}" for n in notes][:10]}
    phase(task_id, "проверка")
    return {"ok": True}


@DBOS.step()
def step_deliver_research(task_id: str, verdict: dict) -> None:
    """Сдача исследования: отчёт владельцу в Telegram (частями до 3500 знаков) и в знания research/…"""
    from . import memory, scout
    st = ctx.store
    card = st.card(task_id)
    rep = card.get("research_report") or {}
    incidents = card.get("research_incidents") or []
    title = (card.get("plan") or {}).get("goal") or card.get("text", "")
    rel = card.get("research_file")
    if not rel:
        rel = memory.save_research(task_id, title[:80], scout.markdown(task_id, title[:200], rep, incidents))
        rel = rel or "не сохранён: в отчёте нашлось похожее на ключ или номер карты"
    card = st.card_update(task_id, accepted=True, verdicts={"claude": verdict}, research_file=rel,
                          result_summary=verdict.get("summary", ""))
    phase(task_id, "сдана", research_file=rel, incidents=len(incidents))
    chat = ctx.owner_chat()
    if not chat:
        return
    for part in scout.chunks(scout.owner_text(task_id, rep, incidents, rel) + "\n"
                             + f"Проверка: Claude — {verdict['verdict']}. {verdict.get('summary', '')[:300]}"):
        ctx.tg.send(chat, part)


@DBOS.step()
def step_kind(task_id: str) -> str:
    return ctx.store.card(task_id).get("kind") or "code"


def usage_suffix(task_id: str) -> str:
    card = ctx.store.card(task_id)
    return f"\nPR (не принят): {card['pr']}" if card.get("pr") else ""


@DBOS.step()
def step_note(task_id: str, gen: int, remarks: list) -> None:
    ctx.store.card_append(task_id, "rework", {"gen": gen, "remarks": remarks})
    ctx.store.log(task_id, "доработка", gen=gen, remarks=remarks)


@DBOS.step()
def step_init_card(task_id: str) -> None:
    st = ctx.store
    if not st.card(task_id).get("text"):
        st.card_update(task_id, text=(st.task(task_id) or {}).get("text", ""), created=int(time.time()),
                       owner_texts=owner_recent_texts())


def owner_recent_texts(n: int = 20) -> list[str]:
    st = ctx.store
    owner = st.get("owner_user_id")
    if not owner:
        return []
    rows = st._x("SELECT text, voice_text FROM updates WHERE user_id=? ORDER BY update_id DESC LIMIT ?",
                 (int(owner), n)).fetchall()
    return [t for row in rows for t in row if t]


# ================================================================ решения владельца и голос (из процесса сообщения)
DECIDE_REPLY = {
    "no_task": "Такой задачи нет.",
    "not_waiting": "Эта задача сейчас не ждёт разрешения.",
    "stale": "Эта кнопка от старой версии плана. Нажмите кнопку под последней карточкой задачи.",
    "stopped": "Сейчас действует «СТОП». Отправьте /go, затем нажмите «Запустить» ещё раз.",
    "already": "Решение по этому запуску уже принято.",
}


@DBOS.step()
def step_decide(task_id: str, decision: str, hash_prefix, update_id: int) -> str:
    r = ctx.store.decide(task_id, decision, hash_prefix, update_id)
    ctx.store.log(task_id, "решение владельца", decision=decision, result=r)
    return r


# ---------------------------------------------------------------- файл в задачу — только с явной связью
FILES_REPLY = {"ok_yes": "Беру файлы в задачу {t}.", "ok_no": "Хорошо, задача {t} — без файла.",
               "late": "Время ответа вышло — файл в задачу {t} не взят. Он ждёт следующую задачу (до суток).",
               "already": "Ответ по файлам задачи {t} уже принят.", "none": "Задача {t} не спрашивала о файлах.",
               "stopped": "Задача {t} уже остановлена или завершена — файл не взят."}


@DBOS.step()
def step_files_offer(task_id: str) -> bool:
    """Задача создана без явной связи с файлом, а ждущие файлы есть: один вопрос со списком и кнопками
    «Да — все» / «Нет». Задача ждёт ответа до 10 минут (план совета строится на полном входе), слот не
    занят. К задачам проекта файлы не прикрепляются и вопрос не задаётся."""
    st = ctx.store
    card = st.card(task_id)
    if card.get("project") or card.get("files_offer") or st.task_files(task_id):
        return bool(card.get("files_offer")) and not card["files_offer"].get("answer")
    pending = st.pending_files(S.ATTACH_PENDING_SEC)
    if not pending:
        return False
    st.files_offer(task_id, [f["id"] for f in pending], int(time.time()) + S.FILES_WAIT_SEC)
    names = ", ".join(f"«{f['name']}»" for f in pending[:10])
    st.log(task_id, "вопрос о файлах", files=[f["name"] for f in pending[:10]])
    chat = ctx.owner_chat()
    if chat:
        word = "файл" if len(pending) == 1 else "файлы"
        ctx.tg.send(chat, f"{task_id}: взять {word} {names} в эту задачу? Жду ответа {S.FILES_WAIT_SEC // 60} минут, "
                          "потом задача пойдёт без файла.",
                    [[("Да — все", f"fy:{task_id}"), ("Нет", f"fn:{task_id}")]])
    return True


@DBOS.step()
def step_files_state(task_id: str) -> str:
    """yes | no | wait | timeout | stopped — состояние ответа (срок проверяет база)."""
    st = ctx.store
    offer = st.card(task_id).get("files_offer") or {}
    if (st.task(task_id) or {}).get("status") in ctx_final():
        return "stopped"
    if offer.get("answer"):
        return offer["answer"]
    if time.time() > offer.get("deadline", 0):
        r = st.files_answer(task_id, "timeout", S.ATTACH_PENDING_SEC)
        return "timeout" if r == "timeout" else (st.card(task_id).get("files_offer") or {}).get("answer", "timeout")
    return "wait"


@DBOS.step()
def step_files_done(task_id: str, state: str) -> None:
    st = ctx.store
    offer = st.card(task_id).get("files_offer") or {}
    taken = st.task_files(task_id)
    st.log(task_id, "ответ о файлах", answer=state, files=[f["name"] for f in taken])
    chat = ctx.owner_chat()
    if state == "timeout" and chat:
        names = [f["name"] for f in st._files(f"WHERE id IN ({','.join('?' * len(offer.get('ids') or [0]))})",
                                               tuple(offer.get("ids") or [0]))]
        word = "Файл" if len(names) == 1 else "Файлы"
        ctx.tg.send(chat, f"{task_id}: {word} {', '.join(f'«{n}»' for n in names)} в задачу не взят"
                          f"{'ы' if len(names) > 1 else ''} — ответа не было {S.FILES_WAIT_SEC // 60} минут.")


def files_offer(task_id: str) -> str:
    if not step_files_offer(task_id):
        return "continue"
    while True:
        state = step_files_state(task_id)
        if state == "stopped":
            return "stopped"
        if state != "wait":
            step_files_done(task_id, state)
            return "continue"
        DBOS.recv("files", timeout_seconds=30)


def decide_files(task_id: str, yes: bool) -> str:
    """Ответ владельца на вопрос о файлах (из процесса его сообщения)."""
    r = step_decide_files(task_id, "yes" if yes else "no")
    if r == "ok":
        DBOS.send(f"task-{task_id}", "files", topic="files")
        r = "ok_yes" if yes else "ok_no"
    return FILES_REPLY[r].format(t=task_id)


@DBOS.step()
def step_decide_files(task_id: str, answer: str) -> str:
    r = ctx.store.files_answer(task_id, answer, S.ATTACH_PENDING_SEC)
    ctx.store.log(task_id, "решение владельца о файлах", answer=answer, result=r)
    return r


def decide(task_id: str, decision: str, hash_prefix, update_id: int) -> str:
    """Вызывается из процесса сообщения владельца (handle_update). M-… — мандат, P-… — проект."""
    from . import projects
    if task_id.startswith("M-"):
        return projects.step_decide_mandate(int(task_id[2:]), decision, hash_prefix, update_id)
    if task_id.startswith("P-"):
        return projects.decide_project(task_id, decision, hash_prefix, update_id)
    r = step_decide(task_id, decision, hash_prefix, update_id)
    if r == "ok":
        DBOS.send(f"task-{task_id}", decision, topic="approval")
        return "Запускаю исполнителя." if decision == "yes" else "Отменено."
    return DECIDE_REPLY.get(r, r)


@DBOS.step()
def step_voice_start(update_id: int) -> dict:
    st = ctx.store
    v = st.get_voice(update_id)
    if not v:
        return {"status": "none"}
    if v.get("text"):
        return {"status": "done", "text": v["text"]}
    job_id = f"voice-{update_id}"
    slot = st.lease([roles.VOICE_SLOT], job_id)
    if not slot:
        return {"status": "busy"}
    r = roles.runner()
    out, _ = r.output(slot, job_id)
    if out is None and r.state(slot) not in ("active", "activating"):
        audio = ctx.tg.download(v["file"], 20_000_000)
        r.start(slot, {"job_id": job_id, "kind": "voice", "timeout": S.VOICE_TIMEOUT_SEC, "language": "ru"},
                {"audio.ogg": audio})
    return {"status": "started", "slot": slot, "job_id": job_id}


@DBOS.step()
def step_voice_poll(update_id: int, job_id: str, slot: str) -> dict:
    r = roles.runner()
    out, _ = r.output(slot, job_id)
    if out is not None:
        ctx.store.release(job_id)
        text = (out.get("result") or "").strip() if out.get("ok") else ""
        if text:
            ctx.store.set_voice_text(update_id, text)
        return {"state": "done", "text": text}
    if r.state(slot) in ("active", "activating", "deactivating"):
        return {"state": "running"}
    return {"state": "gone"}


def transcribe(update_id: int) -> str:
    """Расшифровка голосового сообщения локально (роль voice, без сети). '' — не вышло."""
    waited = gone = 0
    while True:
        s = step_voice_start(update_id)
        if s["status"] == "done":
            return s["text"]
        if s["status"] == "none":
            return ""
        if s["status"] == "busy":
            DBOS.sleep(2)
            waited += 2
            if waited > S.VOICE_TIMEOUT_SEC:
                return ""
            continue
        break
    while waited <= S.VOICE_TIMEOUT_SEC:
        p = step_voice_poll(update_id, s["job_id"], s["slot"])
        if p["state"] == "done":
            return p["text"]
        if p["state"] == "gone":
            gone += 1
            if gone >= 3:
                step_role_kill(s["job_id"], s["slot"])
                return ""
        DBOS.sleep(1)
        waited += 1
    step_role_kill(s["job_id"], s["slot"])
    return ""
