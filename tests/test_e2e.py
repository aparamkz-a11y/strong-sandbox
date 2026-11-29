"""Сквозные проверки ядра на поддельных Telegram, Hermes, GitHub и облачной задаче.

Ядро запускается отдельным процессом, как в Codespace. Каждый тест — с чистым состоянием.
"""
from __future__ import annotations

import base64
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import flag  # noqa: E402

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

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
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
        if u.path.endswith("/pulls"):
            head = parse_qs(u.query).get("head", [""])[0].split(":", 1)[-1]
            return self._json(200, [{"html_url": W.prs[head]}] if head in W.prs else [])
        self._json(404, {})

    def do_POST(self):
        u = urlparse(self.path)
        data = self._body()
        if u.path.endswith("/sendMessage"):
            with W.lock:
                W.sent.append(data["text"])
            return self._json(200, {"ok": True})
        if u.path.endswith("/chat/completions"):
            if W.hermes_mode == "limit":
                return self._json(429, {"error": {"type": "usage_limit_reached"}})
            last = data["messages"][-1]["content"]
            return self._json(200, {"model": "gpt-6-sol",
                                    "choices": [{"message": {"content": f"Ответ Стронга на: {last}"},
                                                 "finish_reason": "stop"}]})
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

    yield {"start": start, "origin": origin, "state": state, "flag_ok": flag_ok, "pair": pair, "env": e}
    for p in procs:
        if p.poll() is None:
            p.kill()
    srv.shutdown()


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
