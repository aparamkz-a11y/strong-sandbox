"""ЗАПУСК УПРАВЛЯЮЩЕГО, часть 1: вид задачи «работа» и проверка О3.

Ядро — отдельным процессом в режиме launch, роли и Telegram — поддельные (как в test_launch.py),
разбор файлов — настоящий (office/render.py). Данные выдуманные.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
import test_launch as L  # noqa: E402
from test_launch import AGREE, OWNER, STRANGER, approve, env, plan  # noqa: E402,F401

openpyxl = pytest.importorskip("openpyxl")
docx = pytest.importorskip("docx")

MARKER = "ZZMARK-7f3q-prais"          # выдуманная метка: не должна появиться в GitHub и в журнале ядра


def xlsx(rows) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Прайс"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def docx_bytes(text: str) -> bytes:
    d = docx.Document()
    d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


PRICE = [["Товар", "Категория", "Цена без НДС"], ["Лист 2 мм", "Лист", 10000], ["Труба 40", "Труба", 2500],
         [MARKER, "Прочее", 100]]


def work_exec(job, tree):
    """Исполнитель «работы»: читает прайс из input/, пишет итог Excel и отчёт Word в output/ и report.json."""
    t = job["task_id"]
    if "previous/itog.xlsx" in tree:                       # продолжение: новая версия на основе прошлой
        ws = openpyxl.load_workbook(io.BytesIO(tree["previous/itog.xlsx"])).active
        out = [[c.value for c in r] for r in ws.iter_rows()]
        rows = out[1:]
        out.append(["Итого", sum(x[1] for x in rows)])
    else:
        src = next(v for k, v in tree.items() if k.startswith("input/") and k.endswith(".xlsx"))
        ws = openpyxl.load_workbook(io.BytesIO(src)).active
        rows = [[c.value for c in r] for r in ws.iter_rows(min_row=2)]
        out = [["Товар", "Цена с НДС"]] + [[r[0], round(r[2] * 1.16, 2)] for r in rows]
    tree["output/itog.xlsx"] = xlsx(out)
    tree["output/otchet.docx"] = docx_bytes(f"Пересчитано позиций: {len(rows)}. Ставка 16%.")
    tree["report.json"] = json.dumps({"task_id": t, "status": "готово", "summary": "цены с НДС посчитаны",
                                      "files": ["itog.xlsx", "otchet.docx"], "tests": "пересчёт вручную"},
                                     ensure_ascii=False)


WORK_PLAN = plan(goal="цены с НДС", files=("itog.xlsx", "otchet.docx"), kind="work")


def all_git_text(origin: Path) -> str:
    """Всё содержимое «GitHub»: все ветки, все файлы, все сообщения коммитов."""
    refs = subprocess.run(["git", "--git-dir", str(origin), "for-each-ref", "--format=%(refname)"],
                          capture_output=True, text=True).stdout.split()
    out = [subprocess.run(["git", "--git-dir", str(origin), "log", "--all", "--format=%B"],
                          capture_output=True, text=True).stdout]
    for ref in refs:
        files = subprocess.run(["git", "--git-dir", str(origin), "ls-tree", "-r", "--name-only", ref],
                               capture_output=True, text=True).stdout.split()
        for f in files:
            out.append(f)
            out.append(subprocess.run(["git", "--git-dir", str(origin), "show", f"{ref}:{f}"],
                                      capture_output=True).stdout.decode(errors="replace"))
    return "\n".join(out)


def wait_docs(n: int, timeout: float = 20) -> list[dict]:
    """Файлы уходят владельцу следом за сообщением «готово» — дождаться всех."""
    end = time.time() + timeout
    while len(L.W.docs) < n and time.time() < end:
        time.sleep(0.2)
    return L.W.docs


def start_work_task(env, caption="задача: посчитай цены с НДС 16% и сделай таблицу Excel и отчёт Word"):
    env["start"]()
    env["pair"]()
    L.W.say_file(OWNER, "prais.xlsx", xlsx(PRICE), caption=caption)
    L.W.wait_sent("Задача T-0001 принята")


# ======================================================================== «работа»
def test_work_task_files_in_files_out_no_github(env):
    L.W.plans = [WORK_PLAN]
    L.W.exec_fn = work_exec
    start_work_task(env)
    card = approve("T-0001")
    assert "Вид: работа" in card["text"] and "в GitHub ничего не уходит" in card["text"]
    assert "Файлы результата: itog.xlsx, otchet.docx" in card["text"] and "Ваши файлы: prais.xlsx" in card["text"]
    done = L.W.wait_sent("T-0001 готово ✅", timeout=60)["text"]
    assert "GPT — ПРИНЯТЬ; Claude — ПРИНЯТЬ" in done and "В GitHub ничего не отправлялось" in done
    env["wait_status"]("T-0001", "сдана")
    wait_docs(2)
    # владелец получил оба файла, Excel — с ценами с НДС
    got = {d["filename"]: d["data"] for d in L.W.docs}
    assert set(got) == {"itog.xlsx", "otchet.docx"}
    ws = openpyxl.load_workbook(io.BytesIO(got["itog.xlsx"])).active
    assert [ws["A2"].value, ws["B2"].value] == ["Лист 2 мм", 11600.0]
    # у «работы» нет пути в GitHub: ни ветки, ни PR, метка нигде в репозитории
    assert L.W.prs == {}
    assert "claude/strong-launch-T-0001" not in subprocess.run(
        ["git", "--git-dir", str(env["origin"]), "branch", "-a"], capture_output=True, text=True).stdout
    assert MARKER not in all_git_text(env["origin"])
    # и не в журнале ядра в открытом виде
    assert MARKER not in (env["state"] / "core.log").read_text(errors="replace")
    # исполнитель получил файл владельца; проверяющие — текстовый вид файлов (настоящий разбор)
    kinds = [j["job"]["kind"] for j in L.W.jobs]
    assert kinds == ["codex", "claude-arch", "claude-exec", "render", "codex", "claude-arch"]
    ex = next(j for j in L.W.jobs if j["job"]["kind"] == "claude-exec")
    assert ex["job"]["work"] is True and "repo" not in ex["job"]
    assert "input/prais.xlsx" in L.untar(ex["files"]["input.tar"])
    assert "input/prais.xlsx" in ex["files"]["prompt.txt"].decode() or "prais.xlsx" in ex["files"]["prompt.txt"].decode()
    verdict = next(j for j in L.W.jobs if j["job"]["kind"] == "codex" and "-verdict" in j["job"]["job_id"])
    vtext = verdict["files"]["prompt.txt"].decode()
    assert "output/itog.xlsx" in vtext and "11600" in vtext and "snapshot.tar" not in verdict["files"]
    # результат — в закрытой папке ядра
    c = env["card"]("T-0001")
    assert c["kind"] == "work" and c["work_files"] == ["itog.xlsx", "otchet.docx"]
    assert (Path(c["work_dir"]) / "itog.xlsx").read_bytes() == got["itog.xlsx"]


def test_work_continuation_builds_on_previous_files(env):
    L.W.plans_for = {"T-0001": [WORK_PLAN],
                     "T-0002": [plan(goal="итог", files=("itog.xlsx", "otchet.docx"), kind="work",
                                     continues="T-0001")]}
    L.W.exec_fn = work_exec
    start_work_task(env)
    approve("T-0001")
    L.W.wait_sent("T-0001 готово ✅", timeout=60)
    n = len(L.W.sent)
    L.W.say(OWNER, "задача: добавь в таблицу итог")
    card = approve("T-0002", after=n)
    assert "Продолжает задачу T-0001: новая версия на основе её файлов" in card["text"]
    L.W.wait_sent("T-0002 готово ✅", timeout=60)
    ex = [j for j in L.W.jobs if j["job"]["kind"] == "claude-exec"][-1]
    assert "previous/itog.xlsx" in L.untar(ex["files"]["input.tar"])
    c = env["card"]("T-0002")
    ws = openpyxl.load_workbook(Path(c["work_dir"]) / "itog.xlsx").active
    assert ws.cell(ws.max_row, 1).value == "Итого"


def test_code_plan_for_owner_files_is_refused(env):
    L.W.plans = [plan(kind="code")]
    start_work_task(env, caption="задача: сделай программу по этому прайсу")
    msg = L.W.wait_sent("план не принят ядром")["text"]
    assert "публичный GitHub" in msg
    env["wait_status"]("T-0001", "ошибка")
    assert not [j for j in L.W.jobs if j["job"]["kind"] == "claude-exec"]


def test_work_result_of_wrong_type_goes_to_rework(env):
    calls = []

    def bad_then_good(job, tree):
        calls.append(job["gen"])
        if job["gen"] == 1:
            tree["output/run.sh"] = "echo hi\n"
            tree["report.json"] = json.dumps({"task_id": job["task_id"], "status": "готово", "summary": "x",
                                              "files": ["run.sh"], "tests": "-"})
        else:
            work_exec(job, tree)
    L.W.plans = [WORK_PLAN]
    L.W.exec_fn = bad_then_good
    start_work_task(env)
    approve("T-0001")
    card2 = approve("T-0001", after=len(L.W.sent))   # карточка доработки
    assert "недопустимого вида: run.sh" in card2["text"]
    L.W.wait_sent("T-0001 готово ✅", timeout=60)
    assert calls == [1, 2]
    assert {d["filename"] for d in wait_docs(2)} == {"itog.xlsx", "otchet.docx"}


def test_work_without_files_rework_quotes_executor_report(env):
    """3.10.1 (T-0019): исполнитель вернул только report.json — в замечании доработки его собственные слова."""
    def stop_then_work(job, tree):
        if job["gen"] == 1:
            tree["report.json"] = json.dumps({"task_id": job["task_id"], "status": "не готово",
                                              "summary": "в файле нет столбца с ценой"}, ensure_ascii=False)
        else:
            work_exec(job, tree)
    L.W.plans = [WORK_PLAN]
    L.W.exec_fn = stop_then_work
    start_work_task(env)
    approve("T-0001")
    card2 = approve("T-0001", after=len(L.W.sent))
    assert "в output/ нет файлов результата" in card2["text"]
    assert "исполнитель написал в report.json: не готово — в файле нет столбца с ценой" in card2["text"]
    L.W.wait_sent("T-0001 готово ✅", timeout=60)


def test_file_without_text_waits_for_instruction(env):
    env["start"]()
    env["pair"]()
    L.W.say_file(OWNER, "foto.jpg", b"\xff\xd8\xff-fake-jpeg", photo=True)
    msg = L.W.wait_sent("Файл получен")["text"]
    assert "Напишите, что с ним сделать" in msg
    rows = env["rows"]("SELECT name, path, task_id FROM files")
    assert rows[0][0].startswith("photo-") and rows[0][1] and rows[0][2] is None
    assert oct(Path(rows[0][1]).stat().st_mode & 0o777) == "0o600"


def test_stranger_file_is_not_downloaded(env):
    env["start"]()
    env["pair"]()
    L.W.say_file(STRANGER, "chuzhoy.xlsx", xlsx(PRICE), caption="задача: посчитай")
    L.W.say(OWNER, "статус")
    L.W.wait_sent("Режим")
    time.sleep(1)
    assert L.W.downloads == []
    assert env["rows"]("SELECT path FROM files") == [(None,)]
    assert env["rows"]("SELECT count(*) FROM tasks") == [(0,)]


# ======================================================================== О3
def test_foreign_account_with_valid_code_is_refused_and_code_dropped(env):
    env["start"]()
    env["pair"]()
    code_file = env["state"] / "pair_code"
    code_file.write_text(f"777777 {int(time.time()) + 900}")      # новый код, как от strong-secrets core
    n = len(L.W.sent)
    L.W.say(STRANGER, "/pair 777777")
    end = time.time() + 20
    while code_file.exists() and time.time() < end:
        time.sleep(0.2)
    assert not code_file.exists()                                  # код больше не действует
    assert env["rows"]("SELECT value FROM kv WHERE key='owner_user_id'") == [(str(OWNER),)]
    end = time.time() + 20                                         # отказ пишется в журнал следом за удалением кода
    while time.time() < end:
        events = [r[0] for r in env["rows"]("SELECT event FROM journal")]
        if "ignored_not_owner_chat" in events:
            break
        time.sleep(0.2)
    assert "pair_code_dropped" in events and "ignored_not_owner_chat" in events
    L.W.say(OWNER, "статус")
    L.W.wait_sent("Режим", after=n)
    assert all("Связь" not in t for t in L.W.texts()[n:])          # чужому ничего не ушло


# ======================================================================== разбор файлов
def test_render_reads_excel_word_pdf(tmp_path):
    sys.path.insert(0, str(ROOT / "office"))
    import render
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Цена", 100])
    ws["C1"] = "=B1*1.16"
    wb.save(tmp_path / "a.xlsx")
    (tmp_path / "b.docx").write_bytes(docx_bytes("Отчёт по прайсу"))
    fpdf = pytest.importorskip("fpdf")
    pdf = fpdf.FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", size=12)
    pdf.cell(text="Price report 116")
    pdf.output(str(tmp_path / "c.pdf"))
    (tmp_path / "d.md").write_text("# Итог\n")
    (tmp_path / "e.bin").write_bytes(b"\0\1")
    (tmp_path / "broken.xlsx").write_bytes(b"not a zip")
    got = {f["name"]: f for f in render.render(tmp_path)}
    assert "A1: Цена | B1: 100 | C1: =B1*1.16" in got["a.xlsx"]["text"]
    assert "Отчёт по прайсу" in got["b.docx"]["text"]
    assert "Price report 116" in got["c.pdf"]["text"]
    assert got["d.md"]["text"] == "# Итог\n"
    assert got["e.bin"]["error"] and got["broken.xlsx"]["error"].startswith("файл не прочитан")


def test_plan_kind_is_required_and_checked():
    from core import schemas
    p = plan()
    assert schemas.parse("plan", p)["kind"] == "code"
    with pytest.raises(schemas.SchemaError):
        schemas.parse("plan", {k: v for k, v in p.items() if k != "kind"})
    with pytest.raises(schemas.SchemaError):
        schemas.parse("plan", dict(p, kind="payment"))


def test_work_result_names_only_plain_allowed_files():
    from core import launch
    ok, bad = launch.work_result_names(["output/itog.xlsx", "otchet.docx", "../x.pdf", "a/b.md", "run.sh",
                                        ".hidden.md", "itog.xlsx"])
    assert ok == ["itog.xlsx", "otchet.docx"] and len(bad) == 4


# ======================================================================== О5: «СТОП» во время «работы»
@pytest.mark.parametrize("phase", ["exec", "render"])
def test_stop_during_work_kills_roles_and_sends_nothing(env, phase):
    L.W.plans = [WORK_PLAN]
    L.W.exec_fn = work_exec
    if phase == "exec":
        L.W.exec_delay = 30
    else:
        L.W.role_delay = 0.3
    start_work_task(env)
    if phase == "render":
        orig = L.W.answer

        def slow_render(slot, job, files):
            if job["kind"] == "render":
                time.sleep(30)
            return orig(slot, job, files)
        L.W.answer = slow_render
    approve("T-0001")
    want = {"exec": "T-0001-exec1", "render": "T-0001-render1"}[phase]
    end = time.time() + 30
    while not L.W.kinds(want) and time.time() < end:
        time.sleep(0.1)
    assert L.W.kinds(want)
    jobs_before = len(L.W.jobs)
    t0 = time.time()
    L.W.say(OWNER, "стоп")
    L.W.wait_sent("СТОП. Новые запуски запрещены")
    env["wait_status"]("T-0001", "остановлена", timeout=30)
    assert time.time() - t0 < 30
    assert any(set(s) >= {"exec1", "exec2", "exec3", "arch-gpt", "arch-claude", "voice"} for s in L.W.stops)
    with L.W.lock:
        assert not any(not j.get("done") for j in L.W.running.values())
    time.sleep(3)
    assert len(L.W.jobs) == jobs_before and L.W.docs == []
    assert "T-0001 готово" not in "\n".join(L.W.texts())


def _recalculated(name: str, data: bytes) -> bytes:
    """Поддельный LibreOffice: книга «пересчитана» — в ней появилась отметка, видная владельцу и проверяющим."""
    wb = openpyxl.load_workbook(io.BytesIO(data))
    wb.active["Z1"] = "пересчитано 11600"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_work_excel_formulas_recalculated_before_review_and_delivery(env):
    """3.10.2: книги результата пересчитываются в разборе — проверяющие видят значения, владелец получает
    пересчитанную книгу; входной файл владельца не пересчитывается."""
    L.W.plans = [WORK_PLAN]
    L.W.exec_fn = work_exec
    seen = []
    L.W.recalc = lambda name, data: (seen.append(name), _recalculated(name, data))[1]
    start_work_task(env)
    approve("T-0001")
    done = L.W.wait_sent("T-0001 готово ✅", timeout=60)["text"]
    assert "не пересчитаны" not in done
    got = {d["filename"]: d["data"] for d in wait_docs(2)}
    assert openpyxl.load_workbook(io.BytesIO(got["itog.xlsx"])).active["Z1"].value == "пересчитано 11600"
    assert seen == ["itog.xlsx"]                          # только результат, не prais.xlsx владельца
    verdict = next(j for j in L.W.jobs if j["job"]["kind"] == "codex" and "-verdict" in j["job"]["job_id"])
    assert "пересчитано 11600" in verdict["files"]["prompt.txt"].decode()


def test_work_excel_recalc_failure_delivers_original_and_says_so(env):
    L.W.plans = [WORK_PLAN]
    L.W.exec_fn = work_exec
    L.W.recalc = lambda name, data: "LibreOffice: код 1"
    start_work_task(env)
    approve("T-0001")
    done = L.W.wait_sent("T-0001 готово ✅", timeout=60)["text"]
    assert "Формулы не пересчитаны в: itog.xlsx" in done
    got = {d["filename"]: d["data"] for d in wait_docs(2)}
    ws = openpyxl.load_workbook(io.BytesIO(got["itog.xlsx"])).active
    assert ws["B2"].value == 11600.0 and ws["Z1"].value is None
