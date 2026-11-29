"""Разбор команд, отчёт исполнителя, классификация запуска, журнал без дублей."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import app, clients  # noqa: E402
from core.store import Store  # noqa: E402


def test_route():
    assert app.route("стоп") == ("stop", "")
    assert app.route("/stop") == ("stop", "")
    assert app.route("Продолжить") == ("go", "")
    assert app.route("статус") == ("status", "")
    assert app.route("задача: добавь функцию mul") == ("task", "добавь функцию mul")
    assert app.route("/task add mul") == ("task", "add mul")
    assert app.route("/pair 123456") == ("pair", "123456")
    assert app.route("Привет, как дела?") == ("chat", "Привет, как дела?")
    assert app.route("остановись, пожалуйста")[0] == "chat"   # только точные команды


def test_task_payload_contains_id_and_generation():
    assert app.task_payload("T-0001", 2, "x").startswith("STRONG_TASK_ID=T-0001\nSTRONG_GEN=2\n")


def test_validate_report():
    ok = json.dumps({"task_id": "T-1", "status": "готово", "summary": "s", "files": [], "tests": "ok"})
    assert app.validate_report(ok, "T-1")[0]
    assert app.validate_report(ok, "T-2")[1] == "номер задачи в отчёте не совпадает"
    assert app.validate_report("не json", "T-1")[1] == "отчёт — не JSON"
    assert "нет полей" in app.validate_report('{"task_id":"T-1"}', "T-1")[1]


def test_store_update_once(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    assert s.save_update(10, 1, "private", 2, "a") is True
    assert s.save_update(10, 1, "private", 2, "a") is False
    assert s.incr("seq") == 1 and s.incr("seq") == 2


def _parallel(n, fn):
    out = [None] * n
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait()
        out[i] = fn(i)

    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


def test_task_limit_is_atomic(tmp_path):
    db = tmp_path / "db.sqlite"
    stores = [Store(db) for _ in range(4)]          # как разные соединения разных процессов
    ids = _parallel(20, lambda i: stores[i % 4].create_task_limited(f"t{i}", 6)[0])
    created = [x for x in ids if x]
    assert len(created) == 6 and len(set(created)) == 6


def test_model_and_fire_limits_are_atomic(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    assert sum(_parallel(30, lambda i: s.take("model_calls", 10))) == 10
    for i in range(12):
        s.create_task_limited(f"t{i}", 100)
    results = _parallel(12, lambda i: s.fire_begin(f"T-{i + 1:04d}", 1, 10)["action"])
    assert results.count("send") == 10
    assert s.used("fires") == 10


def test_fire_begin_after_crash_is_unknown_not_resend(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    tid, _ = s.create_task_limited("x", 6)
    assert s.fire_begin(tid, 1, 10) == {"action": "send"}
    # ядро упало после отправки, итог не записан → повторное выполнение шага
    again = s.fire_begin(tid, 1, 10)
    assert again["action"] == "result" and again["kind"] == "unknown"
    assert s.used("fires") == 1
    # записанный итог возвращается как есть
    tid2, _ = s.create_task_limited("y", 6)
    s.fire_begin(tid2, 1, 10)
    s.fire_end(tid2, 1, "ok", "запущено", "https://claude.ai/code/s", 200)
    assert s.fire_begin(tid2, 1, 10)["session_url"] == "https://claude.ai/code/s"
    assert s.active_permissions() == {tid: 1, tid2: 1}


def test_pairing_rules(tmp_path):
    now = 1_800_000_000
    s = Store(tmp_path / "db.sqlite")
    assert s.pair(1, 1, "111111", "424242", now + 900, 5, now) == "wrong"
    assert s.pair(1, 1, "424242", "424242", now - 1, 5, now) == "expired"
    assert s.pair(1, 1, "424242", None, now + 900, 5, now) == "locked"
    for _ in range(3):
        s.pair(9, 9, "000000", "424242", now + 900, 5, now)
    assert s.pair(9, 9, "000000", "424242", now + 900, 5, now) == "locked"   # 5-я ошибка
    assert s.pair(1, 1, "424242", "424242", now + 900, 5, now) == "locked"   # верный код больше не поможет


def test_new_code_after_lockout_works(tmp_path):
    """Регрессия (GPT, проверка v2): после 5 ошибок новый правильный код тоже отклонялся."""
    now = 1_800_000_000
    s = Store(tmp_path / "db.sqlite")
    for _ in range(5):
        s.pair(9, 9, "000000", "111111", now + 900, 5, now)
    assert s.pair(1, 1, "111111", "111111", now + 900, 5, now) == "locked"   # старый код заблокирован
    # strong-login выдал новый код — счёт ошибок начинается заново
    assert s.pair(9, 9, "000000", "222222", now + 1000, 5, now) == "wrong"
    assert s.pair(1, 1, "222222", "222222", now + 1000, 5, now) == "paired"
    assert s.get("owner_user_id") == "1"


def test_two_owners_impossible(tmp_path):
    db = tmp_path / "db.sqlite"
    stores = [Store(db) for _ in range(2)]
    now = 1_800_000_000
    out = _parallel(2, lambda i: stores[i].pair(100 + i, 100 + i, "424242", "424242", now + 900, 5, now))
    assert sorted(out) == ["already", "paired"]
    assert stores[0].get("owner_user_id") == stores[1].get("owner_chat_id")


def test_fire_begin_refuses_stopped_and_final_tasks(tmp_path):
    """Регрессия (GPT, проверка v2): остановленную задачу можно было запустить и вернуть ей разрешение."""
    s = Store(tmp_path / "db.sqlite")
    t1, _ = s.create_task_limited("a", 6)
    t2, _ = s.create_task_limited("b", 6)
    assert sorted(s.stop_all()) == [t1, t2]
    s.set("stopped", "0")                      # «Продолжить»
    for tid in (t1, t2):
        r = s.fire_begin(tid, 1, 10)
        assert r["action"] == "result" and r["kind"] == "rejected"
    assert s.active_permissions() == {} and s.used("fires") == 0
    s.update_task(t1, status="сдана на проверку")
    assert s.fire_begin(t1, 2, 10)["kind"] == "rejected"
    assert s.fire_begin("T-9999", 1, 10)["kind"] == "rejected"      # несуществующая задача


def test_fire_begin_refuses_while_stopped(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    tid, _ = s.create_task_limited("a", 6)
    s.set("stopped", "1")
    assert s.fire_begin(tid, 1, 10)["kind"] == "rejected"
    assert s.create_task_limited("b", 6) == (None, "stopped")
    assert s.active_permissions() == {}


def test_stop_between_begin_and_send_cancels(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    tid, _ = s.create_task_limited("a", 6)
    assert s.fire_begin(tid, 1, 10) == {"action": "send"}
    s.stop_all()
    assert s.fire_confirm(tid, 1) is False                  # отправки не будет
    assert s.active_permissions() == {}
    assert s.fire_begin(tid, 1, 10)["kind"] == "rejected"   # повтор шага тоже ничего не отправит


def test_concurrent_fire_and_stop(tmp_path):
    """Запуск и «СТОП» одновременно, 40 раз: после «СТОП» ни одна задача не имеет разрешения
    и ни одна не дойдёт до отправки."""
    db = tmp_path / "db.sqlite"
    sa, sb = Store(db), Store(db)
    sent_after_stop = 0
    for i in range(40):
        sa.set("stopped", "0")
        tid, _ = sa.create_task_limited(f"t{i}", 1000)
        res = _parallel(2, lambda k: sa.fire_begin(tid, 1, 1000) if k == 0 else sb.stop_all())
        begin = res[0]
        if begin.get("action") == "send" and sa.fire_confirm(tid, 1):
            sent_after_stop += 1
        assert sa.active_permissions() == {}
        assert sa.task(tid)["status"] == "остановлена"
    assert sent_after_stop == 0


def test_redact_hides_tokens():
    tok = "1234567890:AAH" + "x" * 32
    text = f"HTTPSConnectionPool: /bot{tok}/getUpdates key=abcdef0123456789"
    clean = clients.redact(text, ["abcdef0123456789"])
    assert tok not in clean and "abcdef0123456789" not in clean


def test_telegram_errors_have_no_url():
    tg = clients.Telegram("1234567890:AAH" + "y" * 32, "http://127.0.0.1:9")   # порт закрыт
    try:
        tg.get_updates(0, timeout=1)
    except clients.TelegramError as e:
        assert "bot" not in str(e) and "yyyy" not in str(e)
        assert e.__cause__ is None and e.__suppress_context__
    else:
        raise AssertionError("ожидалась ошибка")


class _Fake(BaseHTTPRequestHandler):
    mode = "ok"

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if _Fake.mode == "ok":
            body = b'{"type":"routine_fire","claude_code_session_id":"s1","claude_code_session_url":"https://claude.ai/code/s1"}'
            self.send_response(200)
        elif _Fake.mode == "paused":
            body, _ = b'{"error":"paused"}', self.send_response(400)
        elif _Fake.mode == "server":
            body, _ = b'{}', self.send_response(503)
        else:  # обрыв без ответа
            self.connection.close()
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_fire_classification():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/fire"
    try:
        _Fake.mode = "ok"
        r = clients.fire(url, "t", "x")
        assert r.kind == "ok" and r.session_url.endswith("/s1")
        _Fake.mode = "paused"
        assert clients.fire(url, "t", "x").kind == "rejected"
        _Fake.mode = "server"
        assert clients.fire(url, "t", "x").kind == "unknown"
        _Fake.mode = "drop"
        assert clients.fire(url, "t", "x").kind == "unknown"
    finally:
        srv.shutdown()


class _FakeHermes(BaseHTTPRequestHandler):
    reply = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = json.dumps(_FakeHermes.reply).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_hermes_error_inside_200_is_not_forwarded():
    import pytest
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHermes)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    h = clients.Hermes(f"http://127.0.0.1:{srv.server_address[1]}", "k")
    try:
        _FakeHermes.reply = {"model": "hermes-agent", "choices": [{"message": {"content": "Привет"}, "finish_reason": "stop"}]}
        assert h.chat([{"role": "user", "content": "x"}]) == ("Привет", "hermes-agent")
        _FakeHermes.reply = {"choices": [{"message": {"content": "API call failed after 3 retries: HTTP 429 usage_limit_reached"},
                                          "finish_reason": "error"}], "hermes": {"failed": True, "error": "usage_limit_reached"}}
        with pytest.raises(clients.HermesUnavailable) as e:
            h.chat([{"role": "user", "content": "x"}])
        assert e.value.reason == "лимит подписки ChatGPT"
        _FakeHermes.reply = {"choices": [{"message": {"content": "API call failed"}, "finish_reason": "error"}],
                             "hermes": {"failed": True, "error": "empty stream"}}
        with pytest.raises(clients.HermesUnavailable) as e:
            h.chat([{"role": "user", "content": "x"}])
        assert e.value.reason == "модель не ответила"
    finally:
        srv.shutdown()
