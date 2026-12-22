"""Ядро STRONG, этап А.

Код управляет, модель предлагает:
- ядро — единственный получатель сообщений бота; каждое сообщение обрабатывается ровно один раз
  (номер update_id = номер процесса DBOS);
- разговор ведёт Hermes через свой API; если Hermes недоступен (лимит ChatGPT), ядро отвечает само
  в том же чате и принимает команды;
- задачи для кода ядро ставит облачной задаче Claude Code и ведёт до отчёта;
- флаг «СТОП/ИДИ» ядро подписывает и переподписывает; разрешение выдаётся на пару
  (задача, поколение запуска); без ядра исполнители останавливаются сами.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dbos import DBOS, DBOSConfig, SetWorkflowID

from . import brief, clients, flag, flagkeeper, gitops, importer, launch, memory, projects, recovery, repos, roles
from . import settings as S
from .store import FINAL, Store

log = logging.getLogger("strong")
ASTANA = timezone(timedelta(hours=5))
store: Store | None = None
tg: clients.Telegram | None = None
REPORT_KEYS = {"task_id", "status", "summary", "files", "tests"}


# ---------------------------------------------------------------- секреты в журналах
def secrets() -> list[str]:
    return [S.TELEGRAM_TOKEN, S.EXECUTOR_TOKEN, S.GITHUB_TOKEN, S.read_secret_file(S.CORE_KEY_FILE),
            S.read_secret_file(S.HERMES_KEY_FILE)] + list(repos.tokens())


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = clients.redact(record.getMessage(), secrets())
        record.args = ()
        if record.exc_info:
            record.exc_text = clients.redact(logging.Formatter().formatException(record.exc_info), secrets())
            record.exc_info = None
        return True


class CancelNoiseFilter(logging.Filter):
    """«СТОП» отменяет процесс задачи, и DBOS пишет об этом ошибку с трассировкой на 40 строк.
    Для процессов задач (task-…) отмена — штатный исход: оставляем одну строку уровня INFO.
    Остальные ошибки DBOS не трогаем."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if (type(exc).__name__ == "DBOSAwaitedWorkflowCancelledError"
                and str(getattr(exc, "workflow_id", "")).startswith("task-")):
            record.msg = f"процесс {exc.workflow_id} отменён командой «СТОП» — штатно"
            record.args = ()
            record.levelno, record.levelname = logging.INFO, "INFO"
            record.exc_info = record.exc_text = None
        return True


def install_redaction() -> None:
    """Фильтры на все обработчики журналов, включая DBOS и urllib3."""
    loggers = [logging.getLogger()] + [logging.getLogger(n) for n in list(logging.root.manager.loggerDict)]
    for lg in loggers:
        for h in getattr(lg, "handlers", []):
            if not any(isinstance(f, CancelNoiseFilter) for f in h.filters):
                h.filters.insert(0, CancelNoiseFilter())   # раньше RedactFilter: тот убирает exc_info
            if not any(isinstance(f, RedactFilter) for f in h.filters):
                h.addFilter(RedactFilter())


def event(name: str, **data) -> None:
    store.event(name, **{k: clients.redact(v, secrets()) if isinstance(v, str) else v for k, v in data.items()})


# ---------------------------------------------------------------- разбор команд
STOP_WORDS = {"/stop", "/стоп", "стоп", "stop", "остановись", "хватит", "отмена", "остановить все",
              "остановись пожалуйста"}
GO_WORDS = {"/go", "/продолжить", "продолжить"}   # как в main: «продолжай» в разговоре СТОП не снимает
STATUS_WORDS = {"/status", "/статус", "статус", "status"}
STOP_HINT = "Сейчас действует «СТОП». Отправьте /go (или «продолжить»), чтобы снова ставить задачи."
FLAG_LATER = f" Флаг пока не опубликован: нет связи с GitHub. Повторяю каждые {flag.HEARTBEAT} с."


def command_word(text: str, commas: bool = True) -> str:
    """Сообщение в виде, в котором оно сравнивается со списками команд: строчные буквы, «ё» как «е»,
    без лишних пробелов, знаков . и ! в конце и без @имя_бота у команд с косой чертой.
    commas=False — запятые тоже не считаются (только для списка остановки)."""
    low = (text or "").lower().replace("ё", "е")
    if not commas:
        low = low.replace(",", " ")
    word = " ".join(low.split()).rstrip(" .!")
    if word.startswith("/"):
        word = word.split("@", 1)[0]      # /go@StrongBBbot
    return word


# T-0001 — задача, M-001 — мандат, P-001 — проект (карточка проекта и есть его мандат)
APPROVE_RE = re.compile(r"^/(да|yes)(?:@\w+)?\s+(T-\d{4}|M-\d{3}|P-\d{3})(?:\s+([0-9a-f]{8,64}))?$", re.I)
DECLINE_RE = re.compile(r"^/(нет|no)(?:@\w+)?\s+(T-\d{4}|M-\d{3}|P-\d{3})(?:\s+([0-9a-f]{8,64}))?$", re.I)
CALLBACK_RE = re.compile(r"^(da|net):(T-\d{4}|M-\d{3}|P-\d{3}):([0-9a-f]{8})$")
MANDATE_WORDS = {"мандат", "/мандат", "/mandate"}
REVOKE_WORDS = {"отозвать мандат", "/отозвать_мандат", "/revoke"}


FILES_CB_RE = re.compile(r"^(fy|fn):(T-\d{4})$")
FILES_RE = re.compile(r"^/(файлы_да|файлы_нет)\s+(T-\d{4})$")


def callback_text(data: str) -> str:
    """Кнопка карточки → команда владельца: «da:T-0001:хеш» → «/да T-0001 хеш»;
    вопрос о файлах: «fy:T-0001» → «/файлы_да T-0001»."""
    f = FILES_CB_RE.fullmatch(data or "")
    if f:
        return f"/{'файлы_да' if f.group(1) == 'fy' else 'файлы_нет'} {f.group(2)}"
    m = CALLBACK_RE.fullmatch(data or "")
    if not m:
        return ""
    return f"/{'да' if m.group(1) == 'da' else 'нет'} {m.group(2)} {m.group(3)}"


def route(text: str) -> tuple[str, str]:
    """Команды — только сообщения, целиком совпавшие со списками. «Стоп!», «Продолжить.» и
    «Остановись, пожалуйста» — команды; «остановись на минуту», «хватит на сегодня», «продолжай» —
    нет: такое сообщение уходит в разговор. Ошибка в сторону «СТОП» безопасна, в сторону «ИДИ» —
    нет, поэтому список остановки шире списка продолжения."""
    t = (text or "").strip()
    low = t.lower()
    word = command_word(t)
    if command_word(t, commas=False) in STOP_WORDS:
        return "stop", ""
    if word in GO_WORDS:
        return "go", ""
    if word in STATUS_WORDS:
        return "status", ""
    if low.startswith("/pair"):
        return "pair", t[5:].strip()
    plain = " ".join(low.strip(" .!").split())
    if S.LAUNCH and plain in MANDATE_WORDS:
        return "mandate", ""
    if S.LAUNCH and plain in REVOKE_WORDS:
        return "revoke", ""
    if S.LAUNCH:
        f = FILES_RE.match(" ".join(t.split()).lower().replace("t-", "T-"))
        if f:
            return "files", f"{'yes' if f.group(1) == 'файлы_да' else 'no'} {f.group(2)}"
        for kind, rx in (("approve", APPROVE_RE), ("decline", DECLINE_RE)):
            m = rx.match(" ".join(t.split()))
            if m:
                return kind, f"{m.group(2).upper()} {m.group(3) or ''}".strip()
    if S.LAUNCH and projects.is_project_order(t):
        return "task", t                           # «Проект: …» — общая задача владельца (проект)
    for prefix in ("/task ", "/задача ", "задача:"):
        if low.startswith(prefix):
            return "task", t[len(prefix):].strip()
    return "chat", t


def task_payload(task_id: str, gen: int, text: str) -> str:
    return f"STRONG_TASK_ID={task_id}\nSTRONG_GEN={gen}\nЗАДАНИЕ:\n{text}\n"


def fmt_time(ts: int | None) -> str:
    return datetime.fromtimestamp(ts, ASTANA).strftime("%H:%M") if ts else ""


def minutes(sec: int) -> str:
    return f"{sec // 60} мин" if sec >= 60 else f"{sec} с"


def is_stopped() -> bool:
    return store.get("stopped", "0") == "1"


def owner_chat() -> int | None:
    v = store.get("owner_chat_id")
    return int(v) if v else None


def read_pair_code() -> tuple[str | None, int]:
    """Файл pair_code: «КОД СРОК_ДО». Нет файла или формат неверный — сопряжение закрыто."""
    parts = S.read_secret_file(S.PAIR_CODE_FILE).split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None, 0
    return parts[0], int(parts[1])


def validate_report(text: str, task_id: str) -> tuple[dict | None, str]:
    try:
        data = json.loads(text)
    except ValueError:
        return None, "отчёт — не JSON"
    if not isinstance(data, dict) or not REPORT_KEYS <= data.keys():
        return None, f"в отчёте нет полей: {sorted(REPORT_KEYS - set(data or {}))}"
    if data.get("task_id") != task_id:
        return None, "номер задачи в отчёте не совпадает"
    return data, ""


# ---------------------------------------------------------------- один ход разговора
_turn_lock = threading.Lock()      # ходы Hermes идут по одному: история разговора линейна
_turn_guard = threading.Lock()
_turn: dict | None = None          # {"id": update_id хода, "calls": вызовов create_task, "replay": bool}; None — хода нет


def turn_marker(update_id: int) -> str:
    """Метка хода в сообщении владельца для Hermes. Стронг передаёт номер из неё в create_task:
    так ядро отличает вызов текущего хода от позднего вызова из прошлого."""
    return f"[STRONG ход {int(update_id)}]"


def turn_open(update_id: int) -> None:
    """В памяти процесса — только отметка «сейчас идёт ход такой-то». Сама связь «задача ↔ ход»
    пишется в базу (tasks.turn_id), и подтверждение владельцу собирается из базы.
    Если у хода в базе уже есть задачи, ход выполняется заново после сбоя ядра (replay)."""
    global _turn
    replay = bool(store.turn_tasks(update_id))
    with _turn_guard:
        _turn = {"id": int(update_id), "calls": 0, "replay": replay}


def turn_close() -> None:
    """Ждёт окончания идущей постановки задачи (create_in_turn держит тот же замок): после закрытия
    хода ни одна задача этого хода уже не появится, и подтверждение из базы — полное."""
    global _turn
    with _turn_guard:
        _turn = None


def create_in_turn(text: str, turn) -> dict:
    """Постановка задачи Стронгом. Проверка хода и запись задачи в базу — под одним замком с закрытием
    хода: задача либо записана до закрытия (и попадёт в подтверждение), либо отклонена.

    Принимается только внутри хода и только с номером этого хода (turn — из метки [STRONG ход N]).
    Вызов без номера, с чужим номером или когда хода нет — отказ: поздний вызов после таймаута,
    вызов из прошлого хода или вызов без контекста.
    Ключ формирует ядро: «turn:<update_id>:<номер вызова в этом ходе>». В ходе, который
    выполняется заново после сбоя ядра и уже ставил задачи, возвращаются только прежние задачи."""
    try:
        turn = int(turn)
    except (TypeError, ValueError):
        turn = None
    with _turn_guard:
        if _turn is None:
            return {"ok": False, "why": "no_turn",
                    "reason": "сейчас нет хода Стронга: задача вне разговора с владельцем не принимается"}
        if turn != _turn["id"]:
            return {"ok": False, "why": "wrong_turn",
                    "reason": ("номер хода не совпадает с текущим: передай turn из метки [STRONG ход N] "
                               "в последнем сообщении владельца")}
        n = _turn["calls"]
        _turn["calls"] += 1
        return step_new_task(text, f"turn:{_turn['id']}:{n}", _turn["id"], allow_new=not _turn["replay"])


def accepted_note(tasks: list | None) -> str:
    return "\n".join(f"Задача {tid} принята (поставил Стронг): {text}" for tid, text in tasks or [])


# ---------------------------------------------------------------- флаг
_flag_lock = threading.Lock()


GO_PUSH_TIMEOUT = 20      # «ИДИ» не держит публикацию дольше: следом может прийти «СТОП»
STOP_PUSH_TIMEOUT = 60
STOP_TRIES = 2            # «СТОП» при сбое отправки повторяется один раз сразу, не ждёт пульса


def publish_flag() -> None:
    """Флаг по режиму в базе. Публикации идут по одной (_flag_lock), но «СТОП» не ждёт зависшую
    отправку «ИДИ»: прерывает её. Прямо перед отправкой (под замком прерывания) сверяются режим и
    ревизия режима: если что-то сменилось — даже GO → STOP → GO, — собранный флаг не уходит,
    публикуется флаг по новому состоянию."""
    if is_stopped():
        flagkeeper.abort_go()
    with _flag_lock:
        superseded = failures = 0     # раздельно: прерванная попытка не съедает повтор «СТОП» (задача 17)
        while True:
            rev = store.mode_rev()            # сначала ревизия, потом режим и разрешения
            state = "STOP" if is_stopped() else "GO"
            tasks = {} if state == "STOP" else store.active_permissions()
            seq = store.incr("flag_seq")

            def still_current(s=state, r=rev) -> bool:
                return store.mode_rev() == r and is_stopped() == (s == "STOP")

            try:
                flagkeeper.publish(S.FLAG_REPO_DIR, S.GIT_REMOTE, S.FLAG_PRIVATE.read_bytes(), state, seq, S.REPO,
                                   tasks=tasks, still_current=still_current,
                                   push_timeout=GO_PUSH_TIMEOUT if state == "GO" else STOP_PUSH_TIMEOUT,
                                   local_path=S.LOCAL_FLAG)
                break
            except flagkeeper.Superseded:
                superseded += 1
                event("flag_superseded", state=state, seq=seq)
                if superseded >= 5:   # режим мечется — пусть разберётся следующий пульс
                    raise
            except Exception as e:
                failures += 1
                if state != "STOP" or failures >= STOP_TRIES:
                    raise
                event("flag_retry", state=state, seq=seq, error=str(e)[:300])
                time.sleep(1)
        store.set("flag_published_at", int(time.time()))


def flag_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            publish_flag()
        except Exception as e:  # без свежего «ИДИ» исполнители сами остановятся
            log.error("флаг не опубликован: %s", e)
            event("flag_error", error=str(e)[:300])
        stop_event.wait(flag.HEARTBEAT)


# ---------------------------------------------------------------- шаги (побочные действия)
@DBOS.step()
def step_send(chat_id: int, text: str) -> None:
    tg.send(chat_id, text)


@DBOS.step()
def notify(text: str) -> None:
    chat = owner_chat()
    if chat:
        tg.send(chat, text)


@DBOS.step()
def step_hermes(update_id: int, user_text: str) -> dict:
    if not store.take("model_calls", S.MAX_MODEL_CALLS_PER_DAY):
        event("model_limit")
        # Ход мог начаться до падения ядра, и задачи этого хода уже в базе: подтверждение не теряем.
        return {"ok": False, "reason": f"суточный лимит обращений к модели ({S.MAX_MODEL_CALLS_PER_DAY})",
                "retry_at": None, "accepted": store.turn_tasks(update_id)}
    hermes = clients.Hermes(S.HERMES_URL, S.read_secret_file(S.HERMES_KEY_FILE))
    with _turn_lock:
        note = files_note() if S.LAUNCH else ""
        state = brief.state_brief(store, is_stopped()) if S.LAUNCH else ""   # Р1: факты ядра перед ответом
        content = "\n\n".join(p for p in (user_text, note, state, turn_marker(update_id)) if p)
        messages = store.last_history(S.HISTORY_TURNS) + [{"role": "user", "content": content}]
        failure = None
        turn_open(update_id)
        try:
            text, model, model_real = hermes.chat(messages)
        except clients.HermesUnavailable as e:
            failure = e
        finally:
            turn_close()
        # Задачи этого хода — из базы: включая поставленные до падения ядра, если шаг выполняется заново.
        accepted = store.turn_tasks(update_id)
        if failure:
            event("hermes_unavailable", reason=failure.reason, retry_at=failure.retry_at)
            return {"ok": False, "reason": failure.reason, "retry_at": failure.retry_at, "accepted": accepted}
        store.add_history("user", user_text)
        store.add_history("assistant", text, model)
    if not model_real:
        log.warning("настоящая модель Hermes не получена, в журнале псевдоним «%s»", model)
    event("hermes_answer", model=model, model_real=model_real)
    return {"ok": True, "text": text, "model": model, "accepted": accepted}


@DBOS.step()
def step_new_task(text: str, key: str | None = None, turn_id: int | None = None, allow_new: bool = True) -> dict:
    """key — ключ идемпотентности. Шаг может выполниться второй раз (ядро упало после записи задачи,
    но до записи итога шага): с тем же ключом вернётся прежняя задача, existing=True.
    «Проект: …» — общая задача владельца: создаётся проект (P-…), а не задача."""
    if S.LAUNCH and projects.is_project_order(text):
        r = projects.step_new_project(text, "hermes" if turn_id else "telegram", key or "")
        if not r["ok"]:
            return {"ok": False, "why": "project", "reason": r["reason"]}
        return {"ok": True, "task_id": r["project_id"], "existing": r["repeat"]}
    task_id, why = store.create_task_limited(text, S.MAX_TASKS_PER_DAY, key=key, turn_id=turn_id,
                                             allow_new=allow_new)
    if why == "stopped":
        return {"ok": False, "why": "stopped", "reason": STOP_HINT}
    if why == "conflict":
        event("task_conflict", key=key)
        return {"ok": False, "why": "conflict",
                "reason": ("повтор хода после сбоя ядра, а задание отличается от уже принятого в этом ходе. "
                           "Новая задача не создана. Принятые задачи ядро само перечислит владельцу; "
                           "если нужна ещё одна — пусть владелец попросит отдельным сообщением")}
    if why == "replay":
        event("task_replay_refused", key=key)
        return {"ok": False, "why": "replay",
                "reason": ("ход выполняется заново после сбоя ядра: возвращаются только уже принятые в нём "
                           "задачи, новые не создаются. Принятые задачи ядро само перечислит владельцу; "
                           "если нужна ещё одна — пусть владелец попросит отдельным сообщением")}
    if not task_id:
        return {"ok": False, "why": "limit",
                "reason": f"лимит этапа А: не больше {S.MAX_TASKS_PER_DAY} задач в сутки"}
    if why == "existing":
        event("task_replayed", task_id=task_id, key=key)
        return {"ok": True, "task_id": task_id, "existing": True}
    event("task_created", task_id=task_id)
    if S.LAUNCH:
        # файл — в задачу только с явной связью (решение владельца 12.12): подпись к файлу в сообщении,
        # из которого поставлена задача, или это сообщение — ответ на сообщение с файлом / на «Файл получен».
        # Остальные ждущие файлы ядро предложит вопросом «Взять файл … в эту задачу?» (launch.files_offer).
        src = turn_id if turn_id else (int(key[4:]) if key and key.startswith("upd:") else None)
        if src is not None:
            files = store.attach_linked(task_id, [src, store.reply_target(src)], S.ATTACH_PENDING_SEC)
            if files:
                store.log(task_id, "вложения", files=[f["name"] for f in files], link="подпись или ответ")
    return {"ok": True, "task_id": task_id, "existing": False}


@DBOS.step()
def step_fire(task_id: str, gen: int) -> dict:
    """Намерение пишется в базу ДО отправки. Если ядро упадёт после отправки, но до записи итога,
    повторное выполнение шага вернёт «исход неизвестен» и запрос второй раз не отправит."""
    begin = store.fire_begin(task_id, gen, S.MAX_FIRES_PER_DAY)
    if begin["action"] == "result":
        event("fire_replay", task_id=task_id, gen=gen, kind=begin["kind"], detail=begin["detail"])
        return {k: begin[k] for k in ("kind", "detail", "session_url", "status")}
    try:
        publish_flag()   # разрешение (задача, поколение) должно появиться раньше заявки сеанса
    except Exception as e:
        store.fire_end(task_id, gen, "rejected", "флаг не опубликован", None, None)
        event("fire_aborted", task_id=task_id, gen=gen, error=str(e)[:200])
        return {"kind": "rejected", "detail": "флаг не опубликован", "session_url": None, "status": None}
    if not store.fire_confirm(task_id, gen):
        event("fire_cancelled_by_stop", task_id=task_id, gen=gen)
        return {"kind": "rejected", "detail": "отменено: «СТОП» до отправки", "session_url": None, "status": None}
    t = store.task(task_id)
    res = clients.fire(S.EXECUTOR_URL, S.EXECUTOR_TOKEN, task_payload(task_id, gen, t["text"]))
    store.fire_end(task_id, gen, res.kind, res.detail, res.session_url, res.status)
    event("fire", task_id=task_id, gen=gen, kind=res.kind, detail=res.detail, status=res.status)
    return {"kind": res.kind, "detail": res.detail, "session_url": res.session_url, "status": res.status}


@DBOS.step()
def step_claimed(task_id: str, gen: int) -> bool:
    return clients.GitHub(S.GITHUB_TOKEN, S.REPO, S.GITHUB_API).ref_exists(f"claude/strong-claim-{task_id}-g{gen}")


@DBOS.step()
def step_result(task_id: str) -> dict | None:
    gh = clients.GitHub(S.GITHUB_TOKEN, S.REPO, S.GITHUB_API)
    branch = f"claude/strong-{task_id}"
    if not gh.ref_exists(branch):
        return None
    text = gh.get_file(branch, f"strong-report/{task_id}.json")
    if text is None:
        return None
    report, err = validate_report(text, task_id)
    pr = gh.find_pr(branch)
    if not pr:
        title = f"STRONG {task_id}: " + str((report or {}).get("summary", "результат"))[:60]
        pr = gh.create_pr(branch, title, f"Создано ядром STRONG. Отчёт: `strong-report/{task_id}.json`")
    store.update_task(task_id, pr_url=pr, report=text[:4000])
    return {"report": report, "error": err, "pr": pr}


@DBOS.step()
def step_is_stopped() -> bool:
    return is_stopped()


@DBOS.step()
def step_set_status(task_id: str, status: str) -> None:
    store.update_task(task_id, status=status)
    if status in FINAL:
        try:
            publish_flag()   # снять разрешение с завершённой задачи сразу, не дожидаясь пульса
        except Exception as e:
            log.error("флаг после завершения %s: %s", task_id, e)


# ---------------------------------------------------------------- процессы (DBOS)
def wait_claim(task_id: str, gen: int) -> str:
    waited = 0
    while waited < S.CLAIM_WAIT_SEC:
        if step_is_stopped():
            return "stopped"
        if step_claimed(task_id, gen):
            return "claimed"
        DBOS.sleep(S.POLL_SEC)
        waited += S.POLL_SEC
    return "none"


@DBOS.workflow()
def task_flow(task_id: str) -> str:
    gen = 1
    res = step_fire(task_id, gen)
    if res["kind"] == "rejected":
        step_set_status(task_id, "отказ запуска")
        notify(f"{task_id}: облачная задача не запустилась ({res['detail']}). Повтора не делаю.")
        return "rejected"
    if res["kind"] == "ok":
        notify(f"{task_id}: исполнитель запущен. Сеанс: {res['session_url']}")
    else:
        notify(f"{task_id}: исход запуска неизвестен ({res['detail']}). Повторно вслепую не запускаю — жду заявку сеанса.")

    claim = wait_claim(task_id, gen)
    if claim == "stopped":
        step_set_status(task_id, "остановлена")
        return "stopped"
    if claim == "none" and res["kind"] == "unknown":
        gen = 2   # новое поколение: старый сеанс (если всё же проснётся) флаг больше не пустит
        notify(f"{task_id}: заявки нет {minutes(S.CLAIM_WAIT_SEC)}. Делаю единственный повторный запуск (поколение 2).")
        res = step_fire(task_id, gen)
        if res["kind"] == "ok":
            notify(f"{task_id}: исполнитель запущен (поколение 2). Сеанс: {res['session_url']}")
        else:
            notify(f"{task_id}: повторный запуск: {res['detail']}. Больше запусков не будет.")
        claim = wait_claim(task_id, gen) if res["kind"] != "rejected" else "none"
        if claim == "stopped":
            step_set_status(task_id, "остановлена")
            return "stopped"
    if claim == "none":
        step_set_status(task_id, "нет заявки")
        notify(f"{task_id}: сеанс не закрепил задачу. Проверьте историю запусков в claude.ai/code/routines. Дальше не запускаю.")
        return "no_claim"

    waited = 0
    while waited < S.RESULT_WAIT_SEC:
        if step_is_stopped():
            step_set_status(task_id, "остановлена")
            return "stopped"
        result = step_result(task_id)
        if result:
            if result["error"]:
                step_set_status(task_id, "нужна проверка")
                notify(f"{task_id}: работа сдана, но отчёт не принят ({result['error']}). PR: {result['pr']}")
                return "bad_report"
            r = result["report"]
            step_set_status(task_id, "сдана на проверку")
            notify(f"{task_id}: {r['status']}. {r['summary']}\nТесты: {r['tests']}\nPR: {result['pr']}\n"
                   f"Влить может только владелец.")
            return "done"
        DBOS.sleep(S.POLL_SEC * 2)
        waited += S.POLL_SEC * 2
    step_set_status(task_id, "нет результата")
    notify(f"{task_id}: результата нет за {minutes(S.RESULT_WAIT_SEC)}.")
    return "timeout"


@DBOS.workflow()
def handle_update(update_id: int) -> str:
    row = step_load_update(update_id)
    if not row:
        return "missing"
    _, chat_id, chat_type, user_id, text = row
    kind, arg = route(text)

    owner = step_get_owner()
    if not owner:
        if kind != "pair":
            step_event("ignored_unpaired", user_id=user_id)
            return "ignored"
        if chat_type != "private" or chat_id != user_id:
            step_event("pair_not_private", user_id=user_id, chat_type=chat_type)
            return "ignored"
        outcome = step_pair(user_id, chat_id, arg)
        if outcome == "paired":
            step_send(chat_id, "Связь с ядром STRONG установлена. Я отвечаю только вам и только в этом личном чате.")
        return outcome
    if str(user_id) != owner or str(chat_id) != step_get_owner_chat() or chat_type != "private":
        if kind == "pair":
            step_drop_pair_code()          # О3: владелец уже есть — выданный код больше не действует
        step_event("ignored_not_owner_chat", user_id=user_id, chat_type=chat_type)
        return "ignored"

    if S.LAUNCH and step_has_files(update_id):
        got = step_fetch_files(update_id)
        lines = []
        if got["got"]:
            lines.append("Файл получен: " + ", ".join(got["got"]) + ".")
        lines += [f"Файл {n} не принят: {why}." for n, why in got["failed"]]
        if text and memory.SAVE_RE.match(text):        # «в память»: документ — в память, задача не ставится
            saved = step_memory_save(update_id, memory.SAVE_RE.match(text).group(1))
            step_send(chat_id, ("Сохранил в память: " + ", ".join(saved)) if saved else
                      "Не сохранил: в документе похоже на ключ, пароль или номер карты — такое в память не пишу.")
            return "memory"
        if not text:
            lines.append("Напишите, что с ним сделать (можно ответом на это сообщение), — я поставлю задачу, "
                         "результат пришлю файлом.")
            step_send_file_ack(chat_id, " ".join(lines), update_id)
            return "file"
        if got["failed"]:
            step_send_file_ack(chat_id, " ".join(lines), update_id)

    if not text and S.LAUNCH and step_has_voice(update_id):
        text = launch.transcribe(update_id)       # локально, роль voice без сети
        if not text:
            step_send(chat_id, "Не удалось расшифровать голосовое сообщение. Повторите или напишите текстом.")
            return "voice_failed"
        step_send(chat_id, f"Понял так: «{text[:1500]}»")
        kind, arg = route(text)
        if kind == "pair":
            kind = "chat"
    if kind == "files":
        yes, task_id = arg.split(" ", 1)
        step_send(chat_id, launch.decide_files(task_id, yes == "yes"))
        return kind
    if kind in ("approve", "decline"):
        task_id, _, h = arg.partition(" ")
        step_send(chat_id, launch.decide(task_id, "yes" if kind == "approve" else "no", h or None, update_id))
        return kind
    if kind in ("stop", "go"):
        reply = mode_reply(kind, step_mode(update_id, kind))
        if kind == "go" and S.LAUNCH:
            resumed = projects.step_go_all_projects()
            for pid in resumed:
                projects.wake(pid)
            if resumed:
                reply += " Проекты продолжают с того же места: " + ", ".join(resumed) + "."
        step_send(chat_id, reply)
        return kind
    if kind == "status":
        step_send(chat_id, step_status_text())
        return "status"
    if kind == "mandate":
        reply = projects.step_show_mandate()
        if reply:
            step_send(chat_id, reply)
        return "mandate"
    if kind == "revoke":
        step_send(chat_id, projects.step_revoke_mandates())
        return "revoke"
    if kind == "pair":
        step_drop_pair_code()
        step_send(chat_id, "Связь уже установлена.")
        return "already"
    if kind == "task":
        if step_is_stopped():
            step_send(chat_id, STOP_HINT)
            return "stopped"
        created = step_new_task(arg, f"upd:{update_id}")
        if not created["ok"]:
            step_send(chat_id, created["reason"])
            return "limit"
        start_task(created["task_id"])
        if created["task_id"].startswith("P-"):
            step_send(chat_id, f"Проект {created['task_id']} принят. Архитекторы составляют план проекта — "
                               "пришлю карточку проекта на утверждение.")
            return "project"
        step_send(chat_id, f"Задача {created['task_id']} принята. Сообщу о каждом шаге здесь.")
        return "task"
    if kind == "chat" and S.LAUNCH and text and importer.IMPORT_RE.match(text):
        r = importer.step_import_start(text, update_id)        # «импорт CRM» — этап 0 проекта (PR (2))
        if not r["ok"]:
            step_send(chat_id, r["reason"])
            return "import_refused"
        importer.start(r["iid"])
        step_send(chat_id, f"{r['iid']}: делаю копию CRM ({r['source']}) в {r['target']} — без истории, без секретов, "
                           "данных клиентов и частей других систем. Архитекторы проверят копию до отправки; пришлю PR.")
        return "import"
    if kind == "chat" and S.LAUNCH and text:
        pc = step_project_command(text)
        if pc and pc[0] == "pstop":
            res = step_stop_project(pc[1])
            cancel_task_flows(res["tasks"])
            step_send(chat_id, f"Проект {pc[1]} остановлен за {res['seconds']} с: задач остановлено "
                               f"{len(res['tasks'])}, слотов погашено {len(res['slots'])}. Остальные задачи и проекты "
                               "не затронуты. Продолжить — «продолжить <имя проекта>» или /go.")
            return "project_stop"
        if pc and pc[0] == "pgo":
            step_send(chat_id, projects.step_go_project(pc[1]))
            projects.wake(pc[1])
            return "project_go"
        q = memory.ASK_RE.match(text)
        if q:
            step_send(chat_id, step_memory_answer(q.group(1)))
            return "memory_answer"
        if command_word(text) in ("сводка", "/сводка", "/summary"):
            step_send(chat_id, projects.step_summary() or "Идущих проектов нет — сводки нет.")
            return "summary"
        m = projects.LIMIT_RE.match(text)
        if m:
            step_send(chat_id, projects.step_limit_report(int(m.group(1))))
            return "limit_pct"
    if not text:
        step_send(chat_id, "Голосовые сообщения на этапе А не обрабатываются. Напишите текстом.")
        return "voice"
    answer = step_hermes(update_id, text)
    note = accepted_note(answer.get("accepted"))   # одно сообщение: ответ Стронга и запись ядра о задаче
    if answer["ok"]:
        step_send(chat_id, "\n\n".join(p for p in (answer["text"], note) if p) or "…")
        return "chat"
    when = fmt_time(answer.get("retry_at"))
    step_send(chat_id, (note + "\n\n" if note else "")
                       + f"Сейчас не могу ответить по существу: {answer['reason']}."
                       + (f" Модель вернётся примерно в {when} по Астане." if when else "")
                       + " Работают команды: «статус», «стоп», «продолжить», «задача: …».")
    return "fallback"


def stop_closed_project(pid: str) -> None:
    """Закрываемый проект: его задачи останавливаются, как по «стоп <проект>», и их процессы отменяются."""
    cancel_task_flows(projects.stop_project_now(pid)["tasks"])


def startup_migrate() -> None:
    """Разовый перенос процессов проектов прежних версий (recovery.migrate). Повтор после сбоя безопасен."""
    try:
        moved = (recovery.close_listed(store, projects.remember, stop=stop_closed_project)
                 + recovery.migrate(store, projects.remember))
        if moved:
            event("dbos_migrated", items=moved)
    except Exception as e:
        log.exception("перенос процессов прежних версий")
        event("dbos_recovery_error", error=str(e)[:300])


def startup_watchdog(stop_event: threading.Event) -> None:
    """Сторож: у проектов в работе и незавершённых задач есть живой процесс. Через S.WATCHDOG_DELAY после
    запуска: поднятые процессы успевают запустить свои; копия ядра, прожившая секунды (двойной перезапуск
    при установке), сторожа не запускает."""
    if stop_event.wait(S.WATCHDOG_DELAY):
        return
    try:
        w = recovery.watchdog(store, FINAL)
        if w["projects"] or w["tasks"]:
            event("dbos_orphans", projects=w["projects"], tasks=w["tasks"])
            log.warning("процессы без хода после обновления: проекты %s, задачи %s", w["projects"], w["tasks"])
        chat = owner_chat()
        if w["lines"] and chat:
            tg.send(chat, "\n".join(w["lines"]))
    except Exception as e:                          # сторож не должен мешать ядру работать
        log.exception("проверка процессов после обновления")
        event("dbos_recovery_error", error=str(e)[:300])


@DBOS.step()
def step_send_file_ack(chat_id: int, text: str, update_id: int) -> None:
    mid = tg.send(chat_id, text)
    store.save_msg_ref(chat_id, mid, update_id, None, by_bot=True)


@DBOS.step()
def step_memory_save(update_id: int, note: str) -> list[str]:
    files = [f for f in store.update_files(update_id) if f.get("path") and not f.get("error")]
    saved = memory.save_documents(files, note)
    event("memory_saved", files=len(saved))
    return saved


@DBOS.step()
def step_memory_answer(query: str) -> str:
    return memory.answer(query)


@DBOS.step()
def step_project_command(text: str):
    return projects.project_command(store, text)


@DBOS.step()
def step_stop_project(pid: str) -> dict:
    return projects.stop_project_now(pid)


@DBOS.step()
def step_has_voice(update_id: int) -> bool:
    return store.get_voice(update_id) is not None


@DBOS.step()
def step_load_update(update_id: int):
    row = store.get_update(update_id)
    return list(row) if row else None


@DBOS.step()
def step_get_owner() -> str | None:
    return store.get("owner_user_id")


@DBOS.step()
def step_get_owner_chat() -> str | None:
    return store.get("owner_chat_id")


@DBOS.step()
def step_event(name: str, **data) -> None:
    event(name, **data)


@DBOS.step()
def step_drop_pair_code() -> None:
    """Сопряжение уже есть: код, выданный strong-secrets, сразу перестаёт действовать (О3)."""
    if S.PAIR_CODE_FILE.exists():
        S.PAIR_CODE_FILE.unlink(missing_ok=True)
        event("pair_code_dropped")


@DBOS.step()
def step_pair(user_id: int, chat_id: int, code: str) -> str:
    expected, expires_at = read_pair_code()
    outcome = store.pair(user_id, chat_id, code, expected, expires_at, S.PAIR_MAX_FAILURES, int(time.time()))
    if outcome in ("paired", "locked", "expired"):
        S.PAIR_CODE_FILE.unlink(missing_ok=True)   # код больше не действует
    if outcome == "paired":
        (S.STATE / "paired").write_text("1")
    event("pair_" + outcome, user_id=user_id)
    return outcome


def publish_mode_flag() -> bool:
    """Флаг сразу после смены режима. Нет связи с GitHub — не падаем: режим уже записан в базе,
    владелец получит ответ, а флаг опубликует flag_loop (он читает режим из базы)."""
    try:
        publish_flag()
        return True
    except Exception as e:
        log.error("флаг после смены режима не опубликован: %s", e)
        event("flag_error", error=str(e)[:300])
        return False


def cancel_task_flows(task_ids: list) -> None:
    """Задачи уже помечены в базе как остановленные; отмена процессов — уборка, а не защита:
    процесс задачи и сам перестанет запускать и ждать, увидев «СТОП» в базе."""
    for task_id in task_ids:
        try:
            DBOS.cancel_workflow(f"task-{task_id}")
        except Exception as e:
            log.warning("отмена task-%s: %s", task_id, e)


@DBOS.step()
def step_mode(update_id: int, kind: str) -> dict:
    """Сетевая часть команды владельца «стоп»/«продолжить». Сам режим уже записан в базе потоком
    приёма (apply_mode). Флаг публикуется по режиму, который в базе СЕЙЧАС: если следом пришла
    другая команда, устаревшее «ИДИ» не будет опубликовано поверх более свежего «СТОП»."""
    res = store.apply_mode(update_id, kind)   # обычно уже применено; повтор ничего не меняет
    if kind == "stop" and S.LAUNCH and is_stopped():
        roles.stop_all()                       # юниты ролей — вместе с cgroup (фон, setsid, nohup)
        store.release_dead_leases()
    cancel_task_flows(res["stopped"])
    published = publish_mode_flag()
    if kind == "stop":
        event("stop", cancelled=len(res["stopped"]), flag=published)
    else:
        event("go", flag=published)
    return {"stopped": len(res["stopped"]), "flag": published, "applied": res["applied"],
            "stopped_now": is_stopped()}


def mode_reply(kind: str, res: dict) -> str:
    """Ответ владельцу пишется по фактическому режиму на момент ответа: ответы на две быстрые
    команды могут прийти в любом порядке, но каждый говорит правду."""
    if kind == "stop" and not res["stopped_now"]:
        return (f"СТОП выполнен: остановлено задач {res['stopped']}. Следом пришла команда «продолжить» — "
                "сейчас режим: работа. Остановленные задачи не возобновляются.")
    if kind == "go" and res["stopped_now"]:
        return "«Продолжить» выполнено, но следом пришла остановка — сейчас действует «СТОП»."
    if kind == "stop":
        if res["flag"]:
            return (f"СТОП. Новые запуски запрещены, флаг «СТОП» опубликован. Остановлено задач: {res['stopped']}. "
                    "Хук заблокирует исполнителей: перед командами терминала и действиями вне песочницы — сразу, "
                    "перед чтением и правкой файлов — в течение 5 секунд.")
        return (f"СТОП. Новые запуски запрещены. Остановлено задач: {res['stopped']}." + FLAG_LATER
                + f" Исполнители остановятся сами: разрешение живёт не дольше {flag.GO_TTL} с.")
    return ("Продолжаю. " + ("Флаг «ИДИ» опубликован." if res["flag"] else FLAG_LATER.strip())
            + " Остановленные задачи не возобновляются — их сеансы флаг больше не пустит. Нужное поставьте заново.")


@DBOS.step()
def step_stop() -> dict:
    """«СТОП» по команде Стронга (инструмент stop_all)."""
    stopped = store.stop_all()   # режим «СТОП» и остановка задач — одной транзакцией
    if S.LAUNCH:
        roles.stop_all()
        store.release_dead_leases()
    cancel_task_flows(stopped)
    published = publish_mode_flag()   # «СТОП» без разрешений; задачи сняты — «Продолжить» их не оживит
    event("stop", cancelled=len(stopped), flag=published)
    return {"stopped": len(stopped), "flag": published}


@DBOS.step()
def step_status_text() -> str:
    lines = [f"Режим: {'СТОП' if is_stopped() else 'работа'}. Сегодня: задач {store.used('tasks')} из "
             f"{S.MAX_TASKS_PER_DAY}, запусков {store.used('fires')} из {S.MAX_FIRES_PER_DAY}, "
             f"обращений к модели {store.used('model_calls')} из {S.MAX_MODEL_CALLS_PER_DAY}."]
    if S.MODE == "launch":   # ЗАПУСК-1: отдельный потолок обращений к архитекторам
        lines[0] += f" Архитекторы: {store.used('arch_calls')} из {S.MAX_ARCH_CALLS_PER_DAY}."
    for t in store.tasks(5):
        lines.append(f"{t['id']} — {t['status']}" + (f" — {t['pr_url']}" if t.get("pr_url") else ""))
    return "\n".join(lines)


def start_task(task_id: str) -> None:
    if S.LAUNCH and task_id.startswith("P-"):
        projects.start_project(task_id)  # совет плана проекта → карточка проекта → этапы
        return
    if S.LAUNCH:
        launch.start(task_id)          # совет → разрешение → исполнитель → проверка (ЗАПУСК-1)
        return
    with SetWorkflowID(f"task-{task_id}"):
        DBOS.start_workflow(task_flow, task_id)


# ---------------------------------------------------------------- приём Telegram
SAFE_NAME_RE = re.compile(r"[^\w.\- ()\[\]+,=№]", re.U)


def safe_name(name: str, fallback: str) -> str:
    """Имя файла без папок, управляющих знаков и точек в начале; не длиннее 120 знаков."""
    base = (name or "").replace("\\", "/").split("/")[-1]
    base = SAFE_NAME_RE.sub("_", base).strip(" .")
    if len(base) > 120:
        stem, dot, ext = base.rpartition(".")
        base = (stem[:110] + dot + ext[:9]) if dot else base[:120]
    return base or fallback


def message_files(msg: dict, uid: int) -> list[tuple[str, str, int]]:
    """Документ или фото из сообщения: (номер файла Telegram, имя, размер)."""
    out = []
    doc = msg.get("document") or {}
    if doc.get("file_id"):
        out.append((str(doc["file_id"])[:300], safe_name(str(doc.get("file_name") or ""), f"file-{uid}"),
                    int(doc.get("file_size") or 0)))
    photos = [p for p in (msg.get("photo") or []) if isinstance(p, dict) and p.get("file_id")]
    if photos:
        best = max(photos, key=lambda p: (int(p.get("file_size") or 0), int(p.get("width") or 0)))
        out.append((str(best["file_id"])[:300], f"photo-{uid}.jpg", int(best.get("file_size") or 0)))
    return out


def kb(size) -> str:
    size = int(size or 0)
    return f"{size / 1024 / 1024:.1f} МБ" if size >= 1024 * 1024 else f"{max(1, size // 1024)} КБ"


@DBOS.step()
def step_fetch_files(update_id: int) -> dict:
    """Скачать файлы сообщения владельца в закрытую папку ядра. Повтор шага не скачивает второй раз."""
    got, failed = [], []
    for f in store.update_files(update_id):
        if f["path"]:
            got.append(f["name"])
            continue
        try:
            if int(f["size"] or 0) > S.MAX_ATTACH_BYTES:
                raise clients.TelegramError("Telegram getFile: файл слишком большой")
            data = tg.download(store_file_id(f["id"]), S.MAX_ATTACH_BYTES)
            d = S.FILES_DIR / str(int(update_id))
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = d / f["name"]
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            store.file_saved(f["id"], str(path), hashlib.sha256(data).hexdigest(), len(data))
            got.append(f["name"])
        except clients.TelegramError as e:
            store.file_failed(f["id"], str(e))
            failed.append((f["name"], "больше 20 МБ" if "большой" in str(e) else "не скачался"))
    if got or failed:
        event("files_received", update_id=update_id, saved=len(got), failed=len(failed))
    return {"got": got, "failed": failed}


def store_file_id(row_id: int) -> str:
    row = store._x("SELECT file_id FROM files WHERE id=?", (row_id,)).fetchone()
    return row[0] if row else ""


@DBOS.step()
def step_has_files(update_id: int) -> bool:
    return bool(store.update_files(update_id))


def files_note() -> str:
    """Для Стронга: какие файлы владельца ждут задачи (имена и размеры; содержимое модели не видит)."""
    pending = store.pending_files(S.ATTACH_PENDING_SEC)
    if not pending:
        return ""
    return ("[STRONG вложения владельца, ещё не в задаче: " + "; ".join(f"{f['name']} ({kb(f['size'])})"
                                                                       for f in pending[:10])
            + ". Файл попадёт в задачу, только если он подписан задачей, задача — ответ на сообщение с файлом, "
              "или владелец ответит «Да» на вопрос ядра «Взять файл в эту задачу?». Результат будет файлами.]")


def from_owner(user_id, chat_id, chat_type: str) -> bool:
    owner, chat = store.get("owner_user_id"), store.get("owner_chat_id")
    return bool(owner) and str(user_id) == owner and str(chat_id) == chat and chat_type == "private"


def dispatch_update(uid: int, text: str, user_id, chat_id, chat_type: str) -> None:
    """«Стоп» и «продолжить» владельца меняют режим в базе прямо здесь, в потоке приёма, в порядке
    прихода сообщений и без сети (миллисекунды). Поэтому порядок команд сохраняется, а зависший
    GitHub или Telegram не задерживает следующую команду. Флаг и ответ — в процессе сообщения,
    как у всех сообщений. Повторный старт с тем же номером процесса ничего не повторит."""
    kind = route(text)[0]
    if kind in ("stop", "go") and from_owner(user_id, chat_id, chat_type):
        try:
            store.apply_mode(uid, kind)
            if kind == "stop":
                flagkeeper.abort_go()   # зависшая отправка «ИДИ» не задержит публикацию «СТОП»
                if S.LAUNCH and is_stopped():
                    roles.stop_all_async()   # юниты ролей гасятся сразу, не дожидаясь процесса сообщения
        except Exception as e:   # не применилось здесь — применит процесс сообщения (step_mode)
            log.error("режим upd-%s: %s", uid, type(e).__name__)
    with SetWorkflowID(f"upd-{uid}"):
        DBOS.start_workflow(handle_update, uid)


def poll_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            offset = int(store.get("tg_offset", "0"))
            for u in tg.get_updates(offset, S.TG_LONGPOLL_SEC, callbacks=S.LAUNCH):
                uid = int(u["update_id"])
                voice = None
                if S.LAUNCH and u.get("callback_query"):
                    cq = u["callback_query"]
                    msg = cq.get("message") or {}
                    sender = cq.get("from") or {}
                    text = callback_text(str(cq.get("data", "")))
                    try:
                        tg.answer_callback(str(cq.get("id", "")), "Принято")
                    except clients.TelegramError:
                        pass
                else:
                    msg = u.get("message") or {}
                    sender = msg.get("from") or {}
                    text = msg.get("text") or (msg.get("caption") or "" if S.LAUNCH else "")
                    voice = msg.get("voice") if S.LAUNCH else None
                chat = msg.get("chat") or {}
                user_id, chat_id, chat_type = sender.get("id", 0), chat.get("id", 0), chat.get("type", "")
                store.save_update(uid, chat_id, chat_type, user_id, text)
                # для связи «ответ на сообщение с файлом»: только сообщения владельца, ключ — чат и номер (Р6)
                if S.LAUNCH and not u.get("callback_query") and from_owner(user_id, chat_id, chat_type):
                    store.save_msg_ref(chat_id, msg.get("message_id"), uid,
                                       (msg.get("reply_to_message") or {}).get("message_id"))
                if voice and not text and voice.get("file_id"):
                    store.save_voice(uid, str(voice["file_id"])[:300], int(voice.get("duration") or 0))
                if S.LAUNCH and not u.get("callback_query"):
                    for file_id, name, size in message_files(msg, uid):
                        store.save_file(uid, file_id, name, size)   # скачивается только у владельца
                dispatch_update(uid, text, user_id, chat_id, chat_type)
                store.set("tg_offset", uid + 1)                   # подтверждаем только после записи
        except clients.TelegramError as e:
            if e.status == 409:
                # Сообщения бота уже забирает другой получатель. Двух получателей быть не должно.
                log.error("второй получатель Telegram обнаружен (409) — ядро останавливается")
                event("telegram_conflict")
                raise SystemExit("Другой процесс уже принимает сообщения бота. Это ядро остановлено.")
            log.error("приём Telegram: %s", e)
            stop_event.wait(5)
        except Exception as e:
            log.error("приём Telegram: %s", type(e).__name__)
            stop_event.wait(5)


# ---------------------------------------------------------------- узкие инструменты для Hermes (MCP)
class CoreAPI(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _auth(self) -> bool:
        key = S.read_secret_file(S.CORE_KEY_FILE)
        return bool(key) and self.headers.get("Authorization") == f"Bearer {key}"

    def _reply(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._auth():
            return self._reply(401, {"error": "нет доступа"})
        if self.path == "/status":
            if S.LAUNCH:                      # Р1: тот же текст состояния, что ядро даёт Hermes перед ответом
                return self._reply(200, {"text": brief.state_brief(store, is_stopped(), limit=1500)})
            return self._reply(200, {"text": step_status_text()})
        if self.path.startswith("/memory?"):        # поиск по памяти (только чтение, ответ — со ссылкой на файл)
            from urllib.parse import parse_qs, urlparse
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0][:200]
            return self._reply(200, {"text": memory.answer(q)})
        self._reply(404, {"error": "нет такого инструмента"})

    def do_POST(self):
        if not self._auth():
            return self._reply(401, {"error": "нет доступа"})
        length = min(int(self.headers.get("Content-Length", "0")), 20000)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._reply(400, {"error": "неверный JSON"})
        if self.path == "/task":
            text = str(data.get("text", "")).strip()
            if not text:
                return self._reply(400, {"error": "пустое задание"})
            created = create_in_turn(text, data.get("turn"))
            if not created["ok"]:
                if created["why"] in ("no_turn", "wrong_turn"):   # поздний вызов, прошлый ход, без номера
                    event("task_refused", turn=str(data.get("turn"))[:20])
                    return self._reply(409, {"error": created["reason"]})
                if created["why"] == "stopped":
                    return self._reply(409, {"error": "действует СТОП; снимает его только владелец командой /go"})
                return self._reply(429 if created["why"] == "limit" else 409, {"error": created["reason"]})
            start_task(created["task_id"])   # номер процесса = номер задачи: второй раз не запустится
            if created["task_id"].startswith("P-") and not created["existing"]:
                notify(f"Проект {created['task_id']} принят (поставил Стронг). Архитекторы составляют план "
                       "проекта — пришлю карточку на утверждение.")
            # Подтверждение владельцу ядро соберёт из базы в конце хода (задачи с этим turn_id).
            return self._reply(200, {"task_id": created["task_id"], "existing": created["existing"]})
        if self.path == "/stop":
            res = step_stop()
            notify(f"СТОП по команде Стронга. Остановлено задач: {res['stopped']}."
                   + ("" if res["flag"] else FLAG_LATER))
            return self._reply(200, {"stopped": res["stopped"]})
        self._reply(404, {"error": "нет такого инструмента"})


# ---------------------------------------------------------------- запуск
SQLITE_MIN = (3, 42, 0)   # DBOS 3.7 на Python ≥ 3.12 пишет время через unixepoch('subsec')


def require_sqlite(version_info: tuple = None) -> None:
    """На SQLite < 3.42 unixepoch('subsec') молча даёт NULL: время в журнале DBOS пустое или запись падает."""
    import sqlite3
    v = tuple(version_info or sqlite3.sqlite_version_info)
    if v < SQLITE_MIN:
        raise SystemExit(f"SQLite {'.'.join(map(str, v))} < 3.42: ядро не запускается. "
                         "Нужен образ Codespace на Debian 13 (trixie).")


def local_flag_allows(task_id: str, gen: int) -> bool:
    """Разрешает ли локальный флаг (его читает хук исполнителя) эту пару (задача, запуск)."""
    if S.LOCAL_FLAG is None:
        return True
    try:
        from cryptography.hazmat.primitives import serialization
        key = serialization.load_pem_private_key(S.FLAG_PRIVATE.read_bytes(), password=None)
        pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        return flag.verify(pub, S.LOCAL_FLAG.read_text(), S.REPO, task=task_id, gen=gen)[0]
    except Exception:
        return False


def bind_launch() -> None:
    launch.ctx.store = store
    launch.ctx.tg = tg
    launch.ctx.owner_chat = owner_chat
    launch.ctx.is_stopped = is_stopped
    launch.ctx.event = event
    launch.ctx.publish_flag = publish_flag
    launch.ctx.local_flag_allows = local_flag_allows


def main() -> None:
    global store, tg
    require_sqlite()
    S.STATE.mkdir(parents=True, exist_ok=True)
    os.chmod(S.STATE, 0o700)
    os.umask(0o077)
    logging.basicConfig(filename=str(S.LOG_FILE), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    need = [("TELEGRAM_BOT_TOKEN", S.TELEGRAM_TOKEN), ("GITHUB_TOKEN", S.GITHUB_TOKEN),
            ("GITHUB_REPOSITORY", S.REPO)]
    if not S.LAUNCH:
        need += [("STRONG_EXECUTOR_URL", S.EXECUTOR_URL), ("STRONG_EXECUTOR_TOKEN", S.EXECUTOR_TOKEN)]
    missing = [n for n, v in need if not v]
    if missing:
        raise SystemExit("Нет секретов: " + ", ".join(missing))
    if not S.FLAG_PRIVATE.exists():
        raise SystemExit("Нет ключа флага. Сначала выполните strong-login.")
    import fcntl
    lock = open(S.STATE / "core.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # одно ядро на одну папку состояния
    except BlockingIOError:
        raise SystemExit("Ядро уже запущено.")
    (S.STATE / "core.pid").write_text(str(os.getpid()))
    store = Store(S.DB_PATH)
    tg = clients.Telegram(S.TELEGRAM_TOKEN, S.TELEGRAM_API, S.TELEGRAM_FILE_API)
    if S.LAUNCH:
        gitops.install_git_auth(S.GITHUB_TOKEN, S.GIT_REMOTE)
        bind_launch()
        store.release_dead_leases()
        store.mark_flow_v2()
        store.migrate_rewritten()
    # Постоянная версия приложения: DBOS поднимает ждущие процессы только своей версии (recovery.py).
    config: DBOSConfig = {"name": "strong-core", "system_database_url": f"sqlite:///{S.DBOS_PATH}",
                          "application_version": recovery.APP_VERSION}
    DBOS(config=config)
    install_redaction()
    DBOS.launch()   # незавершённые процессы продолжатся с невыполненного шага
    install_redaction()
    if S.LAUNCH:
        startup_migrate()
    stop_event = threading.Event()
    threading.Thread(target=flag_loop, args=(stop_event,), daemon=True).start()
    if S.LAUNCH and S.DAILY:     # сводка владельцу в 09:00 по Астане и копия знаний раз в сутки
        threading.Thread(target=projects.daily_loop, args=(stop_event,), daemon=True, name="strong-daily").start()
    if S.LAUNCH:
        threading.Thread(target=startup_watchdog, args=(stop_event,), daemon=True, name="strong-watchdog").start()
    server = ThreadingHTTPServer(("127.0.0.1", S.CORE_HTTP_PORT), CoreAPI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("ядро запущено")
    try:
        poll_loop(stop_event)
    finally:
        stop_event.set()
        server.shutdown()


if __name__ == "__main__":
    main()
