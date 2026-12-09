"""Сквозные проверки ядра на поддельных Telegram, Hermes, GitHub и облачной задаче.

Ядро запускается отдельным процессом, как в Codespace. Каждый тест — с чистым состоянием.
"""
from __future__ import annotations

import base64
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import re
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import flag  # noqa: E402
from core.store import today  # noqa: E402
from conftest import hang_hook  # noqa: E402

OWNER, STRANGER, GROUP = 111, 999, -5005
REPO = "owner/sandbox"
BOT_TOKEN = "1234567890:AAH" + "t" * 32


class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.updates: list[dict] = []
        self.sent: list[str] = []
        self.next_id = 100
        self.hermes_mode = "ok"
        self.hermes_real_model: str | None = "gpt-6-sol"   # модель в сеансе Hermes; None — сеанс не найден
        self.hermes_task: str | None = None                # Стронг ставит задачу инструментом create_task
        self.hermes_task_replies: list[dict] = []          # что ядро ответило инструменту
        self.kill_on_chat: int | None = None               # ядро падает посреди хода Стронга
        self.hermes_task_after_crash: str | None = None    # при повторе хода модель пишет задание иначе
        self.tg_hang: dict[str, float] = {}                # начало текста ответа → задержка отправки, с
        self.git_hang = 0.0                                # «GitHub» по HTTP отвечает с такой задержкой
        self.core_url = ""
        self.fire_fail_next = 0
        self.kill_on_fire: int | None = None
        self.fires: list[str] = []
        self.refs: set[str] = set()
        self.files: dict[tuple[str, str], str] = {}
        self.prs: dict[str, str] = {}

    def say(self, user: int, text: str, dup: bool = False, chat: int | None = None, chat_type: str = "private"):
        with self.lock:
            uid = self.next_id
            self.next_id += 1
            u = {"update_id": uid, "message": {"chat": {"id": chat or user, "type": chat_type},
                                               "from": {"id": user}, "text": text}}
            self.updates.append(u)
            if dup:
                self.updates.append(json.loads(json.dumps(u)))
            return uid

    def wait_sent(self, needle: str, timeout: float = 20) -> str:
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                for m in self.sent:
                    if needle in m:
                        return m
            time.sleep(0.1)
        raise AssertionError(f"нет сообщения с «{needle}». Отправлено: {self.sent}")


W: World = World()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, data, headers=()):
        body = json.dumps(data).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.endswith("/getUpdates"):
            assert f"/bot{BOT_TOKEN}/" in u.path
            offset = int(parse_qs(u.query).get("offset", ["0"])[0])
            time.sleep(0.2)
            with W.lock:
                W.updates = [x for x in W.updates if x["update_id"] >= offset]
                return self._json(200, {"ok": True, "result": list(W.updates)})
        if "/git/ref/heads/" in u.path:
            ref = u.path.split("/git/ref/heads/", 1)[1]
            return self._json(200, {"ref": ref}) if ref in W.refs else self._json(404, {})
        if "/contents/" in u.path:
            path = u.path.split("/contents/", 1)[1]
            branch = parse_qs(u.query).get("ref", [""])[0]
            text = W.files.get((branch, path))
            if text is None:
                return self._json(404, {})
            return self._json(200, {"content": base64.b64encode(text.encode()).decode()})
        if "/hang.git/" in u.path:                  # зависший GitHub для публикации флага
            time.sleep(W.git_hang)
            return self._json(404, {})
        if u.path.endswith("/pulls"):
            head = parse_qs(u.query).get("head", [""])[0].split(":", 1)[-1]
            return self._json(200, [{"html_url": W.prs[head]}] if head in W.prs else [])
        if "/hermes/api/sessions/" in u.path:
            if self.headers.get("Authorization") != "Bearer " + "h" * 64 or not W.hermes_real_model:
                return self._json(404, {})
            sid = u.path.rsplit("/", 1)[1]
            return self._json(200, {"object": "hermes.session", "session": {"id": sid, "model": W.hermes_real_model}})
        self._json(404, {})

    def do_POST(self):
        u = urlparse(self.path)
        data = self._body()
        if u.path.endswith("/sendMessage"):
            for prefix, delay in W.tg_hang.items():   # зависший Telegram на одном из ответов
                if data["text"].startswith(prefix):
                    time.sleep(delay)
            with W.lock:
                W.sent.append(data["text"])
            return self._json(200, {"ok": True})
        if u.path.endswith("/chat/completions"):
            last = data["messages"][-1]["content"]
            m = re.search(r"\n\n\[STRONG ход (\d+)\]$", last)
            assert m, f"в сообщении владельца нет метки хода: {last!r}"
            last = last[:m.start()]
            if W.hermes_task:
                # Как настоящий Hermes: во время хода зовёт инструмент create_task (MCP → ядро /task)
                # и передаёт номер хода из метки.
                r = requests.post(f"{W.core_url}/task", json={"text": W.hermes_task, "turn": int(m.group(1))},
                                  timeout=20, headers={"Authorization": "Bearer " + "c" * 64})
                W.hermes_task_replies.append(dict(r.json(), status=r.status_code))
                if W.kill_on_chat:
                    # Задача уже в базе ядра, а ядро падает, не дождавшись ответа Hermes.
                    os.kill(W.kill_on_chat, signal.SIGKILL)
                    W.kill_on_chat = None
                    W.hermes_task = W.hermes_task_after_crash or W.hermes_task
                    return
            if W.hermes_mode == "limit":
                return self._json(429, {"error": {"type": "usage_limit_reached"}})
            # Как настоящий Hermes: в теле — псевдоним, настоящая модель — в сеансе.
            return self._json(200, {"model": "hermes-agent",
                                    "choices": [{"message": {"content": f"Ответ Стронга на: {last}"},
                                                 "finish_reason": "stop"}]},
                              headers=[("X-Hermes-Session-Id", "api-0123456789abcdef")])
        if u.path.endswith("/fire"):
            with W.lock:
                W.fires.append(data["text"])
            if W.kill_on_fire:
                # Запрос дошёл до «облака», и ядро тут же падает — до того, как узнало итог.
                os.kill(W.kill_on_fire, signal.SIGKILL)
                W.kill_on_fire = None
                return
            if W.fire_fail_next > 0:
                W.fire_fail_next -= 1
                return self._json(503, {})
            return self._json(200, {"type": "routine_fire",
                                    "claude_code_session_url": f"https://claude.ai/code/s{len(W.fires)}"})
        if u.path.endswith("/pulls"):
            url = f"https://github.com/{REPO}/pull/{len(W.prs) + 1}"
            W.prs[data["head"]] = url
            return self._json(201, {"html_url": url})
        self._json(404, {})


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def env(tmp_path):
    global W
    W = World()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    origin = tmp_path / "owner" / "sandbox.git"
    origin.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    state = tmp_path / "state"
    state.mkdir()
    priv, pub = flag.generate_keypair()
    (state / "flag_private.pem").write_bytes(priv)
    (state / "pair_code").write_text(f"424242 {int(time.time()) + 900}")
    (state / "hermes_api_key").write_text("h" * 64)
    (state / "core_api_key").write_text("c" * 64)
    e = dict(os.environ, STRONG_STATE=str(state), GITHUB_REPOSITORY=REPO, GITHUB_TOKEN="ghs_" + "g" * 36,
             STRONG_GITHUB_API=f"{base}/gh", STRONG_GIT_REMOTE=str(origin), TELEGRAM_BOT_TOKEN=BOT_TOKEN,
             STRONG_TELEGRAM_API=f"{base}/tg", STRONG_EXECUTOR_URL=f"{base}/fire",
             STRONG_EXECUTOR_TOKEN="sk-ant-oat01-" + "e" * 40, STRONG_HERMES_URL=f"{base}/hermes",
             STRONG_CORE_PORT=str(free_port()), STRONG_POLL_SEC="1", STRONG_CLAIM_WAIT_SEC="4",
             STRONG_RESULT_WAIT_SEC="30", STRONG_TG_LONGPOLL_SEC="1")
    W.core_url = f"http://127.0.0.1:{e['STRONG_CORE_PORT']}"
    procs = []

    def start(**overrides):
        p = subprocess.Popen([sys.executable, "-m", "core.app"], cwd=ROOT, env=dict(e, **overrides),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        procs.append(p)
        for _ in range(100):
            if (state / "core.pid").exists() and (state / "core.pid").read_text() == str(p.pid):
                break
            time.sleep(0.05)
        return p

    def flag_ok(task=None, gen=None):
        text = subprocess.run(["git", "--git-dir", str(origin), "show", "strong-flag:flag.txt"],
                              capture_output=True, text=True).stdout
        return flag.verify(pub, text, REPO, task=task, gen=gen)

    def pair():
        W.say(OWNER, "/pair 424242")
        W.wait_sent("Связь с ядром STRONG установлена")

    def rows(sql, *args):
        db = sqlite3.connect(f"file:{state / 'core.sqlite'}?mode=ro", uri=True, timeout=10)
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()

    yield {"start": start, "origin": origin, "state": state, "flag_ok": flag_ok, "pair": pair, "env": e,
           "rows": rows, "base": base}
    # Диагностика: pytest показывает этот вывод только у упавшего теста (задача 17 — в CI было не
    # видно, почему не опубликован флаг).
    try:
        print("flag_error / flag_retry:", rows("SELECT event, data FROM journal "
                                               "WHERE event IN ('flag_error','flag_retry') ORDER BY id"))
    except Exception as err:
        print("журнал недоступен:", err)
    log = state / "core.log"
    if log.exists():
        print("core.log (хвост):\n" + "\n".join(log.read_text(errors="replace").splitlines()[-40:]))
    (origin / "release-hang").touch()       # зависшие проверки «GitHub» отпускаются вместе с тестом
    for p in procs:
        if p.poll() is None:
            p.kill()
    srv.shutdown()


def journal(env, name: str) -> list[dict]:
    db = sqlite3.connect(f"file:{env['state'] / 'core.sqlite'}?mode=ro", uri=True, timeout=10)
    try:
        return [json.loads(r[0]) for r in db.execute("SELECT data FROM journal WHERE event=? ORDER BY id", (name,))]
    finally:
        db.close()


def wait_flag(env, timeout=10, **kw):
    end = time.time() + timeout
    while time.time() < end:
        ok, _, f = env["flag_ok"](**kw)
        if ok:
            return f
        time.sleep(0.1)
    raise AssertionError(f"флаг не разрешает {kw}: {env['flag_ok'](**kw)[1]}")


def test_pairing_private_only_one_owner(env):
    env["start"]()
    W.say(STRANGER, "привет")
    W.say(OWNER, "/pair 424242", chat=GROUP, chat_type="group")       # верный код, но в группе
    W.say(STRANGER, "/pair 000000")
    time.sleep(2)
    assert W.sent == []
    env["pair"]()
    W.say(STRANGER, "/pair 424242")                                   # второй владелец невозможен
    W.say(OWNER, "как дела", chat=GROUP, chat_type="group")           # владелец, но в группе — молчим
    W.say(OWNER, "как дела", dup=True)                                # дубль — один ответ
    W.wait_sent("Ответ Стронга на: как дела")
    time.sleep(1.5)
    assert sum("как дела" in m for m in W.sent) == 1
    assert len(W.sent) == 2
    assert not (env["state"] / "pair_code").exists()


def test_pairing_locks_after_failures(env):
    env["start"]()
    for _ in range(5):
        W.say(STRANGER, "/pair 000000")
    time.sleep(2)
    W.say(OWNER, "/pair 424242")
    time.sleep(2)
    assert W.sent == [] and not (env["state"] / "pair_code").exists()


def test_pairing_code_expires(env):
    (env["state"] / "pair_code").write_text(f"424242 {int(time.time()) - 1}")
    env["start"]()
    W.say(OWNER, "/pair 424242")
    time.sleep(2)
    assert W.sent == [] and not (env["state"] / "pair_code").exists()


def test_task_flow_generations_and_stop_go(env):
    env["start"]()
    env["pair"]()
    W.hermes_mode = "limit"
    W.say(OWNER, "расскажи план")
    W.wait_sent("Сейчас не могу ответить по существу")
    W.hermes_mode = "ok"

    W.say(OWNER, "задача: добавь функцию mul")
    W.wait_sent("T-0001: исполнитель запущен")
    assert W.fires[0].startswith("STRONG_TASK_ID=T-0001\nSTRONG_GEN=1\n")
    wait_flag(env, task="T-0001", gen=1)                                # разрешение выдано до заявки
    W.refs |= {"claude/strong-claim-T-0001-g1", "claude/strong-T-0001"}
    W.files[("claude/strong-T-0001", "strong-report/T-0001.json")] = json.dumps(
        {"task_id": "T-0001", "status": "готово", "summary": "добавлена mul", "files": [], "tests": "3 passed"},
        ensure_ascii=False)
    assert "/pull/1" in W.wait_sent("T-0001: готово")
    time.sleep(1)
    assert env["flag_ok"](task="T-0001", gen=1)[1] == "задача или поколение запуска не разрешены"  # снято

    # неизвестный исход: ждём заявку, затем ровно один повтор с новым поколением
    W.fire_fail_next = 1
    W.say(OWNER, "задача: добавь функцию sub")
    W.wait_sent("T-0002: исход запуска неизвестен")
    W.wait_sent("T-0002: исполнитель запущен (поколение 2)", timeout=15)
    assert [f.split("\n")[1] for f in W.fires[1:]] == ["STRONG_GEN=1", "STRONG_GEN=2"]
    wait_flag(env, task="T-0002", gen=2)
    assert env["flag_ok"](task="T-0002", gen=1)[1] == "задача или поколение запуска не разрешены"
    W.refs.add("claude/strong-claim-T-0002-g2")

    # «Стоп», затем «Продолжить»: остановленная задача не оживает
    W.say(OWNER, "стоп")
    W.wait_sent("СТОП. Новые запуски запрещены")
    assert env["flag_ok"]()[1] == "СТОП владельца"
    W.say(OWNER, "задача: что-нибудь")
    W.wait_sent("Сейчас действует «СТОП»")
    W.say(OWNER, "продолжить")
    W.wait_sent("Остановленные задачи не возобновляются")
    assert wait_flag(env).tasks == {}
    assert env["flag_ok"](task="T-0002", gen=2)[1] == "задача или поколение запуска не разрешены"
    assert len(W.fires) == 3


def test_crash_right_after_fire_request_no_second_fire(env):
    core = env["start"]()
    env["pair"]()
    W.kill_on_fire = core.pid
    W.say(OWNER, "задача: добавь функцию pow")
    core.wait(timeout=20)                               # ядро упало сразу после отправки запуска
    assert len(W.fires) == 1
    env["start"]()                                      # перезапуск: DBOS продолжает процесс задачи
    W.wait_sent("T-0001: исход запуска неизвестен (ядро прервалось во время запуска)", timeout=20)
    wait_flag(env, task="T-0001", gen=1)
    W.refs |= {"claude/strong-claim-T-0001-g1", "claude/strong-T-0001"}   # сеанс на самом деле стартовал
    W.files[("claude/strong-T-0001", "strong-report/T-0001.json")] = json.dumps(
        {"task_id": "T-0001", "status": "готово", "summary": "добавлена pow", "files": [], "tests": "ok"})
    W.wait_sent("T-0001: готово", timeout=30)
    assert len(W.fires) == 1, "второго запуска быть не должно"


def test_no_secrets_in_logs_or_databases(env):
    port = free_port()                                   # закрытый порт: ошибки сети по адресу с токеном бота
    core = env["start"](STRONG_TELEGRAM_API=f"http://127.0.0.1:{port}")
    time.sleep(8)
    core.kill()
    files = {"core.out": core.stdout.read().decode(errors="replace")}
    for name in ("core.log", "core.sqlite", "dbos.sqlite"):
        p = env["state"] / name
        if p.exists():
            files[name] = p.read_bytes().decode(errors="replace")
    assert "приём Telegram" in files["core.log"]
    e = env["env"]
    for name, text in files.items():
        for secret in (BOT_TOKEN, e["STRONG_EXECUTOR_TOKEN"], e["GITHUB_TOKEN"], "c" * 64, "h" * 64):
            assert secret not in text, f"секрет найден в {name}"
    assert (env["state"].stat().st_mode & 0o077) == 0, "каталог состояния должен быть 700"
    for name in ("core.log", "core.sqlite", "dbos.sqlite"):
        assert (env["state"] / name).stat().st_mode & 0o077 == 0, f"{name} доступен другим"


def test_new_pair_code_after_lockout(env):
    """Регрессия (GPT, проверка v2): после блокировки кода новый код из strong-login работает."""
    env["start"]()
    for _ in range(5):
        W.say(STRANGER, "/pair 000000")
    time.sleep(2)
    assert not (env["state"] / "pair_code").exists()
    (env["state"] / "pair_code").write_text(f"777111 {int(time.time()) + 900}")   # как делает strong-login
    W.say(OWNER, "/pair 777111")
    W.wait_sent("Связь с ядром STRONG установлена")


def test_task_and_stop_arrive_together(env):
    """Регрессия (GPT, проверка v2): «задача» и «СТОП» одновременно — после «Продолжить»
    задача не запускается и разрешения не получает."""
    env["start"]()
    env["pair"]()
    with W.lock:                                      # обе команды придут одной пачкой
        for text in ("задача: добавь функцию div", "стоп"):
            uid = W.next_id
            W.next_id += 1
            W.updates.append({"update_id": uid, "message": {"chat": {"id": OWNER, "type": "private"},
                                                            "from": {"id": OWNER}, "text": text}})
    W.wait_sent("СТОП. Новые запуски запрещены")
    time.sleep(3)
    fires_before_go = len(W.fires)
    assert fires_before_go <= 1
    assert env["flag_ok"]()[1] == "СТОП владельца"
    W.say(OWNER, "продолжить")
    W.wait_sent("Остановленные задачи не возобновляются")
    assert wait_flag(env).tasks == {}
    time.sleep(6)                                     # дольше ожидания заявки в тесте
    assert len(W.fires) == fires_before_go, "после «Продолжить» остановленная задача запущена"
    assert env["flag_ok"](task="T-0001", gen=1)[1] == "задача или поколение запуска не разрешены"
    assert env["flag_ok"](task="T-0001", gen=2)[1] == "задача или поколение запуска не разрешены"


def test_journal_records_real_model(env):
    """Этап А (9.1): в журнале ядра писался псевдоним hermes-agent вместо модели."""
    env["start"]()
    env["pair"]()
    W.say(OWNER, "привет")
    W.wait_sent("Ответ Стронга на: привет")
    time.sleep(0.5)
    assert journal(env, "hermes_answer") == [{"model": "gpt-6-sol", "model_real": True}]
    W.hermes_real_model = None                       # сеанс не найден: ответ всё равно уходит владельцу
    W.say(OWNER, "ещё раз")
    W.wait_sent("Ответ Стронга на: ещё раз")
    time.sleep(0.5)
    assert journal(env, "hermes_answer")[1] == {"model": "hermes-agent", "model_real": False}
    assert "псевдоним «hermes-agent»" in (env["state"] / "core.log").read_text()


def test_task_from_strong_is_confirmed_once(env):
    """Этап А (9.6): на одну задачу приходило два «принята» — от ядра и от Hermes."""
    env["start"]()
    env["pair"]()
    W.hermes_task = "добавь функцию multiply"
    W.say(OWNER, "сделай умножение")
    msg = W.wait_sent("Задача T-0001 принята (поставил Стронг): добавь функцию multiply")
    assert msg.startswith("Ответ Стронга на: сделай умножение\n\n")      # одно сообщение: ответ и запись ядра
    W.wait_sent("T-0001: исполнитель запущен")
    time.sleep(1)
    assert sum("принята" in m for m in W.sent) == 1, W.sent
    assert journal(env, "task_created") == [{"task_id": "T-0001"}]

    # Hermes поставил задачу и тут же упёрся в лимит: задача не теряется, сообщение по-прежнему одно
    W.hermes_task, W.hermes_mode = "добавь функцию divide", "limit"
    W.say(OWNER, "сделай деление")
    msg = W.wait_sent("Задача T-0002 принята (поставил Стронг): добавь функцию divide")
    assert "Сейчас не могу ответить по существу" in msg
    W.wait_sent("T-0002: исполнитель запущен")
    time.sleep(1)
    assert sum("принята" in m for m in W.sent) == 2, W.sent


def test_only_exact_go_commands_lift_stop(env):
    """Этап А (9.5) и решение владельца 01.12: «СТОП» снимают только /go, /продолжить, «продолжить».
    «Продолжай» уходит в разговор, Стронг подсказывает /go, а режим остаётся «СТОП»."""
    env["start"]()
    env["pair"]()
    W.say(OWNER, "Стоп!")
    W.wait_sent("СТОП. Новые запуски запрещены")
    assert env["flag_ok"]()[1] == "СТОП владельца"
    W.say(OWNER, "задача: что-нибудь")
    assert "/go" in W.wait_sent("Сейчас действует «СТОП»")
    W.say(OWNER, "Продолжай.")
    W.wait_sent("Ответ Стронга на: Продолжай.")
    assert env["rows"]("SELECT value FROM kv WHERE key='stopped'") == [("1",)]
    assert env["flag_ok"]()[1] == "СТОП владельца"
    W.say(OWNER, "Продолжить!")
    W.wait_sent("Остановленные задачи не возобновляются")
    wait_flag(env)


def test_stop_cancel_leaves_no_traceback(env):
    """Этап А (9.7): отмена задачи через «СТОП» оставляла в core.out трассировку DBOS на 40 строк."""
    core = env["start"]()
    env["pair"]()
    W.say(OWNER, "задача: добавь функцию mul")
    W.wait_sent("T-0001: исполнитель запущен")
    W.say(OWNER, "стоп")
    W.wait_sent("СТОП. Новые запуски запрещены")
    time.sleep(4)                                     # дольше шага опроса: процесс задачи успел заметить отмену
    core.kill()
    out = core.stdout.read().decode(errors="replace")
    assert "Traceback" not in out and "ERROR" not in out, out[-2000:]
    assert "процесс task-T-0001 отменён командой «СТОП» — штатно" in out


def test_crash_during_strong_turn_does_not_duplicate_task(env):
    """Ответ GPT на отчёт (п. 2 и 3). Ядро падает после create_task, но до конца хода Стронга.
    После перезапуска DBOS выполняет ход заново, и Hermes зовёт create_task второй раз.
    Раньше: вторая задача под новым номером, второй запуск исполнителя, а подтверждение о первой
    задаче терялось вместе с памятью процесса."""
    core = env["start"]()
    env["pair"]()
    W.hermes_task = "добавь функцию power"
    W.hermes_task_after_crash = "добавь возведение в степень"     # те же намерения другими словами
    W.kill_on_chat = core.pid
    W.say(OWNER, "сделай возведение в степень")
    core.wait(timeout=20)
    assert W.hermes_task_replies == [{"task_id": "T-0001", "existing": False, "status": 200}]
    assert not any("принята" in m for m in W.sent)                # владелец ещё ничего не знает о задаче
    env["start"]()                                                # перезапуск: ход выполняется заново
    msg = W.wait_sent("Задача T-0001 принята (поставил Стронг): добавь функцию power", timeout=30)
    assert msg.startswith("Ответ Стронга на: сделай возведение в степень\n\n")
    # повтор с другой формулировкой на тот же ключ — конфликт: ни новой задачи, ни чужого номера
    second = W.hermes_task_replies[1]
    assert second["status"] == 409 and "task_id" not in second and "отличается" in second["error"]
    time.sleep(8)                                                 # дольше ожидания заявки в тесте
    assert env["rows"]("SELECT id, text, idem_key, turn_id FROM tasks") == [
        ("T-0001", "добавь функцию power", "turn:101:0", 101)]
    assert env["rows"]("SELECT value FROM counters WHERE name='tasks'") == [(1,)]   # лимит списан один раз
    assert journal(env, "task_created") == [{"task_id": "T-0001"}]
    assert journal(env, "task_conflict") == [{"key": "turn:101:0"}]
    assert sum("принята" in m for m in W.sent) == 1, W.sent
    assert not any("T-0002" in m for m in W.sent), W.sent
    assert all(f.startswith("STRONG_TASK_ID=T-0001\n") for f in W.fires) and 1 <= len(W.fires) <= 2, W.fires


def batch(*texts):
    """Несколько сообщений владельца приходят ядру одной пачкой."""
    with W.lock:
        for text in texts:
            uid = W.next_id
            W.next_id += 1
            W.updates.append({"update_id": uid, "message": {"chat": {"id": OWNER, "type": "private"},
                                                            "from": {"id": OWNER}, "text": text}})


def test_stop_and_go_in_one_batch_keep_their_order(env):
    """Ответ GPT на отчёт (п. 4): «стоп» и «продолжить» меняют режим строго по очереди прихода.
    Раньше каждое сообщение обрабатывалось своим потоком: пришедшие вместе «продолжить» и «стоп»
    могли выполниться в обратном порядке, и режим оставался «работа» после команды «стоп».
    Ответы владельцу могут прийти в любом порядке, но каждый описывает фактический режим."""
    env["start"]()
    env["pair"]()

    def stop_state():
        return env["rows"]("SELECT value FROM kv WHERE key='stopped'")

    for n in range(1, 5):
        batch("продолжить", "стоп")
        end = time.time() + 20
        while time.time() < end and len(W.sent) < 1 + 4 * n - 2:
            time.sleep(0.1)
        time.sleep(0.5)
        assert stop_state() == [("1",)], f"круг {n}"
        assert wait_flag_state(env, "СТОП владельца"), (f"круг {n}", env["flag_ok"](), W.sent[-2:],
                                                         journal(env, "flag_error"))
        batch("Хватит!", "/go")
        end = time.time() + 20
        while time.time() < end and len(W.sent) < 1 + 4 * n:
            time.sleep(0.1)
        time.sleep(0.5)
        assert stop_state() == [("0",)], f"круг {n}"
        wait_flag(env)
    end = time.time() + 30                      # медленная машина CI: последний ответ может опоздать
    while time.time() < end and len(W.sent) < 17:
        time.sleep(0.1)
    replies = W.sent[1:]
    assert len(replies) == 16, replies[-3:]
    # ни один ответ не утверждает ложного: «Продолжаю» не пришло при действующем «СТОП» и наоборот
    for m in replies:
        assert m.startswith(("Продолжаю.", "СТОП.", "СТОП выполнен", "«Продолжить» выполнено")), m
    assert len(journal(env, "stop")) == 8 and len(journal(env, "go")) == 8
    assert env["rows"]("SELECT count(*), sum(applied) FROM mode_log") == [(16, 16)]


def wait_flag_state(env, reason, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if env["flag_ok"]()[1] == reason:
            return True
        time.sleep(0.1)
    return False


def test_stop_is_not_held_by_hanging_github_and_telegram(env):
    """Ответ GPT на PR #5 (п. 3): поток приёма раньше сам публиковал флаг (git до 60 с) и отвечал
    (Telegram до 30 с), и следующий «СТОП» ждал. Теперь режим пишется в базу сразу, а сеть идёт
    отдельно. Испытание: GitHub отвечает через 8 с, ответ на «продолжить» уходит 8 с."""
    W.git_hang = 8
    env["start"](STRONG_GIT_REMOTE=f"{env['base']}/hang.git")
    env["pair"]()
    W.tg_hang = {"Продолжаю.": 8, "«Продолжить» выполнено": 8}
    batch("продолжить", "стоп")
    started = time.time()
    while time.time() - started < 4 and env["rows"]("SELECT value FROM kv WHERE key='stopped'") != [("1",)]:
        time.sleep(0.1)
    assert env["rows"]("SELECT value FROM kv WHERE key='stopped'") == [("1",)], "«СТОП» ждал сеть"
    assert time.time() - started < 4
    assert env["rows"]("SELECT update_id, kind, applied FROM mode_log ORDER BY update_id") == [
        (101, "go", 1), (102, "stop", 1)]
    W.say(OWNER, "задача: что-нибудь")                    # новые задачи запрещены сразу, не через минуту
    W.wait_sent("Сейчас действует «СТОП»", timeout=10)
    # ответы приходят, когда сеть отпускает, и говорят правду о режиме и флаге
    # GitHub недоступен: «СТОП» пробует отправку дважды (2 × 8 с), ответы — после этого
    assert "Флаг пока не опубликован" in W.wait_sent("СТОП. Новые запуски запрещены", timeout=90)
    W.wait_sent("«Продолжить» выполнено, но следом пришла остановка", timeout=90)
    assert not any(m.startswith("Продолжаю.") for m in W.sent)
    assert len(W.fires) == 0


def test_stop_reaches_a_running_executor_despite_hanging_go(env):
    """Ответ GPT на второй коммит PR #5 (п. 2): исполнитель уже работает, отправка «ИДИ» зависла
    в GitHub, владелец шлёт «СТОП». Раньше «СТОП» ждал, пока зависшая отправка не отпустит замок,
    и мог прийти после неё. Теперь «ИДИ» прерывается, «СТОП» виден исполнителю за секунды и
    «ИДИ» поверх него не появляется."""
    env["start"]()
    env["pair"]()
    W.say(OWNER, "задача: добавь функцию mul")
    W.wait_sent("T-0001: исполнитель запущен")
    W.refs.add("claude/strong-claim-T-0001-g1")                    # сеанс закрепил задачу и работает
    wait_flag(env, task="T-0001", gen=1)
    hook_file = env["origin"] / "hooks" / "pre-receive"          # GitHub зависает на любом «ИДИ»
    hook_file.write_text(hang_hook(40))
    hook_file.chmod(0o755)
    W.say(OWNER, "/go")                                          # публикация «ИДИ» уходит и виснет
    time.sleep(3)
    started = time.time()
    W.say(OWNER, "стоп")
    end = time.time() + 15
    while time.time() < end and env["flag_ok"](task="T-0001", gen=1)[1] != "СТОП владельца":
        time.sleep(0.2)
    took = time.time() - started
    assert env["flag_ok"](task="T-0001", gen=1)[1] == "СТОП владельца", env["flag_ok"](task="T-0001", gen=1)
    assert took < 10, took                                        # хук исполнителя видит «СТОП» за секунды
    time.sleep(5)
    assert env["flag_ok"]()[1] == "СТОП владельца"                # прерванное «ИДИ» не легло поверх
    assert env["rows"]("SELECT status FROM tasks") == [("остановлена",)]
    assert journal(env, "flag_superseded")                        # «ИДИ» был прерван, а не дождался
    W.wait_sent("СТОП. Новые запуски запрещены, флаг «СТОП» опубликован", timeout=20)


def test_late_or_foreign_create_task_is_refused(env):
    """Ответ GPT на PR #5 (п. 2): вызов create_task вне хода, из прошлого хода или без номера хода
    отклоняется — ни задачи, ни подтверждения."""
    env["start"]()
    env["pair"]()
    W.say(OWNER, "привет")                                # ход 101
    W.wait_sent("Ответ Стронга на: привет")
    auth = {"Authorization": "Bearer " + "c" * 64}
    for body in ({"text": "поздний вызов", "turn": 101}, {"text": "без номера"}, {"text": "мусор", "turn": "abc"}):
        r = requests.post(f"{W.core_url}/task", json=body, headers=auth, timeout=10)
        assert r.status_code == 409, (body, r.text)
        assert "task_id" not in r.json()
    assert env["rows"]("SELECT count(*) FROM tasks") == [(0,)]
    assert len(journal(env, "task_refused")) == 3
    time.sleep(1)
    assert not any("принята" in m for m in W.sent) and len(W.fires) == 0


def test_confirmation_survives_restart_when_model_limit_is_reached(env):
    """Ответ GPT на PR #5 (п. 5): ядро упало после create_task; пока оно лежало, суточный лимит
    обращений к модели исчерпан. Раньше подтверждение о задаче терялось: ход заканчивался на лимите
    с пустым списком принятых задач."""
    core = env["start"]()
    env["pair"]()
    W.hermes_task = "добавь функцию power"
    W.kill_on_chat = core.pid
    W.say(OWNER, "сделай возведение в степень")
    core.wait(timeout=20)
    db = sqlite3.connect(env["state"] / "core.sqlite", timeout=10)
    db.execute("INSERT INTO counters(day,name,value) VALUES(?,?,200) "
               "ON CONFLICT(day,name) DO UPDATE SET value=200", (today(), "model_calls"))
    db.commit()
    db.close()
    env["start"]()
    msg = W.wait_sent("Задача T-0001 принята (поставил Стронг): добавь функцию power", timeout=30)
    assert "суточный лимит обращений к модели" in msg
    assert len(W.hermes_task_replies) == 1                # к модели повторно не обращались
def test_stop_phrase_and_reply_without_github(env):
    """«Остановись, пожалуйста» — команда «стоп». И «стоп» отвечает владельцу, даже когда флаг
    опубликовать нельзя (нет связи с GitHub): режим записан в базе, новые запуски запрещены."""
    env["start"]()
    env["pair"]()
    W.say(OWNER, "задача: добавь функцию mul")
    W.wait_sent("T-0001: исполнитель запущен")
    gone = env["origin"].with_name("gone.git")
    env["origin"].rename(gone)                                    # GitHub недоступен
    W.say(OWNER, "Остановись, пожалуйста")
    msg = W.wait_sent("СТОП. Новые запуски запрещены")
    assert "Остановлено задач: 1" in msg and "Флаг пока не опубликован" in msg and "120 с" in msg
    assert not any("Ответ Стронга" in m for m in W.sent)          # до Hermes фраза не дошла
    assert env["rows"]("SELECT status FROM tasks") == [("остановлена",)]
    W.say(OWNER, "задача: ещё одна")
    W.wait_sent("Сейчас действует «СТОП»")
    gone.rename(env["origin"])                                    # связь вернулась
    W.say(OWNER, "/go")
    assert "Флаг «ИДИ» опубликован" in W.wait_sent("Продолжаю.")
    assert wait_flag(env).tasks == {}
    assert len(W.fires) == 1
