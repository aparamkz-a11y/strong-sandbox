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

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dbos import DBOS, DBOSConfig, SetWorkflowID

from . import clients, flag, flagkeeper, settings as S
from .store import FINAL, Store

log = logging.getLogger("strong")
ASTANA = timezone(timedelta(hours=5))
store: Store | None = None
tg: clients.Telegram | None = None
REPORT_KEYS = {"task_id", "status", "summary", "files", "tests"}


# ---------------------------------------------------------------- секреты в журналах
def secrets() -> list[str]:
    return [S.TELEGRAM_TOKEN, S.EXECUTOR_TOKEN, S.GITHUB_TOKEN, S.read_secret_file(S.CORE_KEY_FILE),
            S.read_secret_file(S.HERMES_KEY_FILE)]


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = clients.redact(record.getMessage(), secrets())
        record.args = ()
        if record.exc_info:
            record.exc_text = clients.redact(logging.Formatter().formatException(record.exc_info), secrets())
            record.exc_info = None
        return True


def install_redaction() -> None:
    """Фильтр на все обработчики журналов, включая DBOS и urllib3."""
    loggers = [logging.getLogger()] + [logging.getLogger(n) for n in list(logging.root.manager.loggerDict)]
    for lg in loggers:
        for h in getattr(lg, "handlers", []):
            if not any(isinstance(f, RedactFilter) for f in h.filters):
                h.addFilter(RedactFilter())


def event(name: str, **data) -> None:
    store.event(name, **{k: clients.redact(v, secrets()) if isinstance(v, str) else v for k, v in data.items()})


# ---------------------------------------------------------------- разбор команд
def route(text: str) -> tuple[str, str]:
    t = (text or "").strip()
    low = t.lower()
    if low in ("/stop", "/стоп", "стоп"):
        return "stop", ""
    if low in ("/go", "/продолжить", "продолжить"):
        return "go", ""
    if low in ("/status", "/статус", "статус"):
        return "status", ""
    if low.startswith("/pair"):
        return "pair", t[5:].strip()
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


# ---------------------------------------------------------------- флаг
_flag_lock = threading.Lock()


def publish_flag() -> None:
    with _flag_lock:
        state = "STOP" if is_stopped() else "GO"
        tasks = {} if state == "STOP" else store.active_permissions()
        seq = store.incr("flag_seq")
        flagkeeper.publish(S.FLAG_REPO_DIR, S.GIT_REMOTE, S.FLAG_PRIVATE.read_bytes(), state, seq, S.REPO,
                           tasks=tasks)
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
def step_hermes(user_text: str) -> dict:
    if not store.take("model_calls", S.MAX_MODEL_CALLS_PER_DAY):
        event("model_limit")
        return {"ok": False, "reason": f"суточный лимит обращений к модели ({S.MAX_MODEL_CALLS_PER_DAY})",
                "retry_at": None}
    hermes = clients.Hermes(S.HERMES_URL, S.read_secret_file(S.HERMES_KEY_FILE))
    messages = store.last_history(S.HISTORY_TURNS) + [{"role": "user", "content": user_text}]
    try:
        text, model = hermes.chat(messages)
    except clients.HermesUnavailable as e:
        event("hermes_unavailable", reason=e.reason, retry_at=e.retry_at)
        return {"ok": False, "reason": e.reason, "retry_at": e.retry_at}
    store.add_history("user", user_text)
    store.add_history("assistant", text, model)
    event("hermes_answer", model=model)
    return {"ok": True, "text": text, "model": model}


@DBOS.step()
def step_new_task(text: str) -> dict:
    task_id, why = store.create_task_limited(text, S.MAX_TASKS_PER_DAY)
    if why == "stopped":
        return {"ok": False, "reason": "Сейчас действует «СТОП». Напишите «продолжить», чтобы снова ставить задачи."}
    if not task_id:
        return {"ok": False, "reason": f"лимит этапа А: не больше {S.MAX_TASKS_PER_DAY} задач в сутки"}
    event("task_created", task_id=task_id)
    return {"ok": True, "task_id": task_id}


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
        step_event("ignored_not_owner_chat", user_id=user_id, chat_type=chat_type)
        return "ignored"

    if kind == "stop":
        stopped = step_stop()
        step_send(chat_id, f"СТОП. Новые запуски запрещены, флаг «СТОП» опубликован. Остановлено задач: {stopped}. "
                           "Исполнители заблокируются хуком перед следующим действием.")
        return "stop"
    if kind == "go":
        step_go()
        step_send(chat_id, "Продолжаю. Флаг «ИДИ» опубликован. Остановленные задачи не возобновляются — "
                           "их сеансы флаг больше не пустит. Нужное поставьте заново.")
        return "go"
    if kind == "status":
        step_send(chat_id, step_status_text())
        return "status"
    if kind == "pair":
        step_send(chat_id, "Связь уже установлена.")
        return "already"
    if kind == "task":
        if step_is_stopped():
            step_send(chat_id, "Сейчас действует «СТОП». Напишите «продолжить», чтобы снова ставить задачи.")
            return "stopped"
        created = step_new_task(arg)
        if not created["ok"]:
            step_send(chat_id, created["reason"])
            return "limit"
        start_task(created["task_id"])
        step_send(chat_id, f"Задача {created['task_id']} принята. Сообщу о каждом шаге здесь.")
        return "task"
    if not text:
        step_send(chat_id, "Голосовые сообщения на этапе А не обрабатываются. Напишите текстом.")
        return "voice"
    answer = step_hermes(text)
    if answer["ok"]:
        step_send(chat_id, answer["text"] or "…")
        return "chat"
    when = fmt_time(answer.get("retry_at"))
    step_send(chat_id, f"Сейчас не могу ответить по существу: {answer['reason']}."
                       + (f" Модель вернётся примерно в {when} по Астане." if when else "")
                       + " Работают команды: «статус», «стоп», «продолжить», «задача: …».")
    return "fallback"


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
def step_pair(user_id: int, chat_id: int, code: str) -> str:
    expected, expires_at = read_pair_code()
    outcome = store.pair(user_id, chat_id, code, expected, expires_at, S.PAIR_MAX_FAILURES, int(time.time()))
    if outcome in ("paired", "locked", "expired"):
        S.PAIR_CODE_FILE.unlink(missing_ok=True)   # код больше не действует
    if outcome == "paired":
        (S.STATE / "paired").write_text("1")
    event("pair_" + outcome, user_id=user_id)
    return outcome


@DBOS.step()
def step_stop() -> int:
    stopped = store.stop_all()   # режим «СТОП» и остановка задач — одной транзакцией
    for task_id in stopped:
        try:
            DBOS.cancel_workflow(f"task-{task_id}")
        except Exception as e:
            log.warning("отмена task-%s: %s", task_id, e)
    publish_flag()   # «СТОП» без разрешений; задачи сняты — «Продолжить» их не оживит
    event("stop", cancelled=len(stopped))
    return len(stopped)


@DBOS.step()
def step_go() -> None:
    store.set("stopped", "0")
    publish_flag()
    event("go")


@DBOS.step()
def step_status_text() -> str:
    lines = [f"Режим: {'СТОП' if is_stopped() else 'работа'}. Сегодня: задач {store.used('tasks')} из "
             f"{S.MAX_TASKS_PER_DAY}, запусков {store.used('fires')} из {S.MAX_FIRES_PER_DAY}, "
             f"обращений к модели {store.used('model_calls')} из {S.MAX_MODEL_CALLS_PER_DAY}."]
    for t in store.tasks(5):
        lines.append(f"{t['id']} — {t['status']}" + (f" — {t['pr_url']}" if t.get("pr_url") else ""))
    return "\n".join(lines)


def start_task(task_id: str) -> None:
    with SetWorkflowID(f"task-{task_id}"):
        DBOS.start_workflow(task_flow, task_id)


# ---------------------------------------------------------------- приём Telegram
def poll_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            offset = int(store.get("tg_offset", "0"))
            for u in tg.get_updates(offset, S.TG_LONGPOLL_SEC):
                uid = int(u["update_id"])
                msg = u.get("message") or {}
                chat = msg.get("chat") or {}
                store.save_update(uid, chat.get("id", 0), chat.get("type", ""),
                                  (msg.get("from") or {}).get("id", 0), msg.get("text") or "")
                with SetWorkflowID(f"upd-{uid}"):
                    DBOS.start_workflow(handle_update, uid)   # повторный старт с тем же ID ничего не повторит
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
            return self._reply(200, {"text": step_status_text()})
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
            if is_stopped():
                return self._reply(409, {"error": "действует СТОП"})
            created = step_new_task(text)
            if not created["ok"]:
                code = 409 if "СТОП" in created["reason"] else 429
                return self._reply(code, {"error": created["reason"]})
            start_task(created["task_id"])
            notify(f"Задача {created['task_id']} принята (поставил Стронг): {text[:200]}")
            return self._reply(200, {"task_id": created["task_id"]})
        if self.path == "/stop":
            count = step_stop()
            notify(f"СТОП по команде Стронга. Остановлено задач: {count}.")
            return self._reply(200, {"stopped": count})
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


def main() -> None:
    global store, tg
    require_sqlite()
    S.STATE.mkdir(parents=True, exist_ok=True)
    os.chmod(S.STATE, 0o700)
    os.umask(0o077)
    logging.basicConfig(filename=str(S.LOG_FILE), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", S.TELEGRAM_TOKEN), ("GITHUB_TOKEN", S.GITHUB_TOKEN),
                              ("GITHUB_REPOSITORY", S.REPO), ("STRONG_EXECUTOR_URL", S.EXECUTOR_URL),
                              ("STRONG_EXECUTOR_TOKEN", S.EXECUTOR_TOKEN)) if not v]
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
    tg = clients.Telegram(S.TELEGRAM_TOKEN, S.TELEGRAM_API)
    config: DBOSConfig = {"name": "strong-core", "system_database_url": f"sqlite:///{S.DBOS_PATH}"}
    DBOS(config=config)
    install_redaction()
    DBOS.launch()   # незавершённые процессы продолжатся с невыполненного шага
    install_redaction()
    stop_event = threading.Event()
    threading.Thread(target=flag_loop, args=(stop_event,), daemon=True).start()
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
