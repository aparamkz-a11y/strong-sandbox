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
    assert app.route("остановись на минуту, пожалуйста")[0] == "chat"   # только точные команды


def test_route_synonyms_and_punctuation():
    """Снять «СТОП» можно только командами из main: /go, /продолжить, «продолжить» (решение владельца
    01.12 по замечанию GPT: «продолжай» посреди разговора не должно снимать аварийную остановку)."""
    for text in ("/go", "продолжить", "/продолжить", "/go@StrongBBbot", "Продолжить.", "продолжить!", "ПРОДОЛЖИТЬ"):
        assert app.route(text) == ("go", ""), text
    for text in ("go", "Продолжай", "продолжаем", "/continue", "continue", "Продолжай."):
        assert app.route(text)[0] == "chat", text
    for text in ("стоп", "СТОП!", "Стоп.", "/stop", "stop", "/stop@StrongBBbot"):
        assert app.route(text) == ("stop", ""), text
    assert app.route("Статус.") == ("status", "")
    # фразы целиком командами не становятся
    for text in ("продолжай работу над задачей", "не продолжай", "го", "стоп-кран", "go on",
                 "/task.", "задача: продолжай"):
        assert app.route(text)[0] not in ("go", "stop", "status"), text
    assert app.route("задача: продолжай") == ("task", "продолжай")


def test_route_stop_phrases():
    """Ответ GPT на отчёт (п. 4): точные команды остановки, которыми владелец скажет «стоп» по-человечески."""
    for text in ("остановись", "Остановись!", "хватит", "Хватит.", "отмена", "Отмена!", "остановить всё",
                 "Остановить все", "остановись, пожалуйста", "Остановись пожалуйста.", "ОСТАНОВИСЬ,  ПОЖАЛУЙСТА!"):
        assert app.route(text) == ("stop", ""), text
    # только сообщение целиком: длиннее — уже разговор
    for text in ("остановись на минуту", "хватит на сегодня", "отмена задачи T-0001", "остановить всё потом",
                 "не останавливайся", "пожалуйста", "остановись, пожалуйста, и расскажи статус", "хватит?"):
        assert app.route(text)[0] == "chat", text
    # список продолжения — как в main, и запятая к нему не относится
    assert app.GO_WORDS == {"/go", "/продолжить", "продолжить"}
    for text in ("продолжить, пожалуйста", "продолжить,", "продолжай, пожалуйста", "давай", "поехали", "возобнови"):
        assert app.route(text)[0] == "chat", text


def test_accepted_note():
    assert app.accepted_note(None) == "" and app.accepted_note([]) == ""
    assert app.accepted_note([["T-0001", "добавь mul"]]) == "Задача T-0001 принята (поставил Стронг): добавь mul"


def test_task_requires_the_current_turn(tmp_path):
    """Ответ GPT на PR #5 (п. 2): задача принимается только с номером текущего хода.
    Поздний вызов после таймаута, вызов из прошлого хода, вызов без номера — отказ."""
    app.store = Store(tmp_path / "db.sqlite")
    assert app.turn_marker(501) == "[STRONG ход 501]"
    assert app.create_in_turn("а", 501)["why"] == "no_turn"            # хода нет
    app.turn_open(501)
    assert app.create_in_turn("а", 501)["task_id"] == "T-0001"
    assert app.create_in_turn("б", "501")["task_id"] == "T-0002"
    for bad in (None, "", "abc", 500, 502, [501]):
        assert app.create_in_turn("в", bad)["why"] == "wrong_turn", bad
    assert app.create_in_turn("в", 501)["task_id"] == "T-0003"         # отказы счётчик вызовов не сдвигают
    assert app.store.get_task_key("T-0003") == "turn:501:2"
    app.turn_close()
    assert app.create_in_turn("г", 501)["why"] == "no_turn"            # ход закончился — поздний вызов отклонён
    app.turn_open(502)
    assert app.create_in_turn("д", 501)["why"] == "wrong_turn"         # вызов прошлого хода
    assert app.create_in_turn("д", 502)["task_id"] == "T-0004"
    app.turn_close()
    assert app.store.used("tasks") == 4


def test_task_creation_and_turn_close_are_atomic(tmp_path, monkeypatch):
    """Ответ GPT на второй коммит PR #5 (п. 1): между проверкой хода и записью задачи ход мог
    закрыться (таймаут Hermes), ядро собирало подтверждение — и задача появлялась уже без него.
    Искусственная задержка 0,5 с между проверкой и записью."""
    import time
    app.store = Store(tmp_path / "db.sqlite")
    app.turn_open(301)
    real = app.store.create_task_limited

    def slow(*a, **k):
        time.sleep(0.5)
        return real(*a, **k)

    monkeypatch.setattr(app.store, "create_task_limited", slow)
    res = {}
    t = threading.Thread(target=lambda: res.update(app.create_in_turn("задача", 301)))
    t.start()
    time.sleep(0.1)                         # проверка хода пройдена, запись ещё идёт
    app.turn_close()                        # ход закрывается
    accepted = app.store.turn_tasks(301)    # ядро собирает подтверждение
    t.join()
    assert res["ok"] and accepted == [[res["task_id"], "задача"]], (res, accepted)


def test_replayed_turn_returns_only_old_tasks(tmp_path):
    """Ответ GPT на второй коммит PR #5 (п. 3): после сбоя модель повторяет ход и пишет прежнюю
    задачу другими словами на свободном номере вызова. Это не должно стать второй задачей."""
    app.store = Store(tmp_path / "db.sqlite")
    app.turn_open(7)
    assert app.create_in_turn("задача А", 7)["task_id"] == "T-0001"
    app.turn_close()
    app.turn_open(7)                                                     # ход выполняется заново
    assert app.create_in_turn("задача А другими словами", 7)["why"] == "conflict"   # номер 0 занят А
    assert app.create_in_turn("задача А ещё иначе", 7)["why"] == "replay"           # номер 1 свободен
    r = app.create_in_turn("задача А", 7)                                 # дословный повтор — прежняя
    assert r["task_id"] == "T-0001" and r["existing"]
    app.turn_close()
    assert app.store.used("tasks") == 1
    app.turn_open(8)                                                     # обычный новый ход
    assert app.create_in_turn("задача Б", 8)["task_id"] == "T-0002"
    app.turn_close()
    app.turn_open(9)                                                     # ход упал до первой задачи —
    app.turn_close()
    app.turn_open(9)                                                     # повтор ведёт себя как новый ход
    assert app.create_in_turn("задача В", 9)["task_id"] == "T-0003"
    app.turn_close()


def test_create_task_is_idempotent_by_key(tmp_path):
    """Ответ GPT на отчёт (п. 2): повтор возвращает прежний номер без новой задачи и без списания лимита.
    Ответ GPT на PR #5 (п. 1): ключ, занятый задачей с другим текстом, — конфликт, а не чужой номер."""
    s = Store(tmp_path / "db.sqlite")
    assert s.create_task_limited("добавь mul", 6, key="turn:501:0", turn_id=501) == ("T-0001", "")
    # шаг Hermes выполняется заново: тот же ключ, текст модель написала другими словами — конфликт
    assert s.create_task_limited("добавь умножение", 6, key="turn:501:0", turn_id=501) == (None, "conflict")
    assert s.used("tasks") == 1 and len(s.tasks()) == 1
    assert s.task("T-0001")["text"] == "добавь mul"            # прежняя задача не переписана
    # тот же текст в том же ходе под другим номером вызова — повтор
    assert s.create_task_limited("добавь mul", 6, key="turn:501:1", turn_id=501) == ("T-0001", "existing")
    # другой ход или другая задача того же хода — новые задачи
    assert s.create_task_limited("добавь div", 6, key="turn:501:1", turn_id=501) == ("T-0002", "")
    assert s.create_task_limited("добавь mul", 6, key="turn:502:0", turn_id=502) == ("T-0003", "")
    assert s.create_task_limited("добавь mul", 6, key="upd:503") == ("T-0004", "")      # команда владельца
    assert s.create_task_limited("добавь mul", 6, key="upd:503") == ("T-0004", "existing")
    assert s.create_task_limited("добавь mul", 6) == ("T-0005", "")                      # без ключа — как раньше
    assert s.create_task_limited("добавь mul", 6) == ("T-0006", "")
    assert s.used("tasks") == 6
    # лимит исчерпан и действует «СТОП»: повтор всё равно возвращает прежний номер
    assert s.create_task_limited("ещё одна", 6, key="upd:504") == (None, "limit")
    s.stop_all()
    assert s.create_task_limited("добавь mul", 6, key="turn:501:0", turn_id=501) == ("T-0001", "existing")
    assert s.create_task_limited("другое", 6, key="turn:501:0", turn_id=501) == (None, "conflict")
    # восстановленный ход: прежние задачи — да, новые — нет
    assert s.create_task_limited("добавь mul", 6, key="turn:501:9", turn_id=501, allow_new=False) == ("T-0001", "existing")
    assert s.create_task_limited("иначе", 6, key="turn:501:9", turn_id=501, allow_new=False) == (None, "replay")
    assert s.create_task_limited("новая", 6, key="upd:505") == (None, "stopped")
    assert s.used("tasks") == 6


def test_replay_in_another_order_never_returns_a_foreign_task(tmp_path):
    """Ответ GPT на PR #5 (п. 1): до сбоя Стронг поставил А и Б; при повторе хода — в другом порядке."""
    s = Store(tmp_path / "db.sqlite")
    assert s.create_task_limited("задача А", 6, key="turn:7:0", turn_id=7) == ("T-0001", "")
    assert s.create_task_limited("задача Б", 6, key="turn:7:1", turn_id=7) == ("T-0002", "")
    # повтор: сначала Б (ключ turn:7:0 занят задачей А), затем А (ключ turn:7:1 занят Б) — по тексту свои
    assert s.create_task_limited("задача Б", 6, key="turn:7:0", turn_id=7) == ("T-0002", "existing")
    assert s.create_task_limited("задача А", 6, key="turn:7:1", turn_id=7) == ("T-0001", "existing")
    # повтор с новой формулировкой на занятый ключ — ни новой задачи, ни чужого номера
    assert s.create_task_limited("задача Б, но иначе", 6, key="turn:7:0", turn_id=7) == (None, "conflict")
    assert s.create_task_limited("задача Б, но иначе", 6, key="turn:7:1", turn_id=7) == (None, "conflict")
    # действительно новый, третий вызов хода — новая задача
    assert s.create_task_limited("задача В", 6, key="turn:7:2", turn_id=7) == ("T-0003", "")
    assert s.used("tasks") == 3 and [t for t, _ in s.turn_tasks(7)] == ["T-0001", "T-0002", "T-0003"]


def test_apply_mode_keeps_the_order_of_commands(tmp_path):
    """Ответ GPT на PR #5 (п. 3): режим меняется в базе в порядке команд, без сети; повтор того же
    сообщения ничего не меняет; команда старее последней режим не трогает."""
    s = Store(tmp_path / "db.sqlite")
    t1, _ = s.create_task_limited("a", 6)
    assert s.apply_mode(10, "go") == {"kind": "go", "stopped": [], "applied": 1}
    assert s.apply_mode(11, "stop") == {"kind": "stop", "stopped": [t1], "applied": 1}
    assert s.get("stopped") == "1" and s.task(t1)["status"] == "остановлена"
    assert s.apply_mode(11, "stop") == {"kind": "stop", "stopped": [t1], "applied": 1}   # повтор
    assert s.apply_mode(10, "go")["applied"] == 1 and s.get("stopped") == "1"            # повтор старого «ИДИ»
    assert s.apply_mode(9, "go") == {"kind": "go", "stopped": [], "applied": 0}          # устаревшая команда
    assert s.get("stopped") == "1"
    assert s.apply_mode(12, "go")["applied"] == 1 and s.get("stopped") == "0"
    assert s.mode_result(12)["kind"] == "go" and s.mode_result(99) is None
    import pytest
    with pytest.raises(ValueError):
        s.apply_mode(13, "status")



def test_go_stop_go_during_flag_preparation(tmp_path, monkeypatch):
    """Ответ GPT на третий коммит PR #5: пока «ИДИ» с разрешением задачи собирается, приходят «СТОП»
    (задача остановлена) и снова «ИДИ». Режим опять GO, но собранный флаг устарел: в нём разрешение
    остановленной задачи. Он не уходит (ревизия режима сменилась); уходит новый «ИДИ» без этой задачи."""
    import subprocess
    from core import flag
    app.store = Store(tmp_path / "db.sqlite")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    private_pem, public_pem = flag.generate_keypair()
    pem = tmp_path / "flag_private.pem"
    pem.write_bytes(private_pem)
    monkeypatch.setattr(app.S, "FLAG_REPO_DIR", tmp_path / "flagrepo")
    monkeypatch.setattr(app.S, "GIT_REMOTE", str(origin))
    monkeypatch.setattr(app.S, "FLAG_PRIVATE", pem)
    monkeypatch.setattr(app.S, "REPO", "owner/sandbox")
    task, _ = app.store.create_task_limited("задача", 6)
    app.store.update_task(task, gen=1, status="в работе")
    assert app.store.apply_mode(10, "go")["applied"] == 1
    real_sign, signed = flag.sign, []

    def sign(*a, **k):
        signed.append(dict(k.get("tasks") or {}))
        if len(signed) == 1:                        # «ИДИ» с разрешением задачи уже собран
            assert app.store.apply_mode(11, "stop")["stopped"] == [task]
            assert app.store.apply_mode(12, "go")["applied"] == 1
        return real_sign(*a, **k)

    monkeypatch.setattr(flag, "sign", sign)
    app.publish_flag()
    text = subprocess.run(["git", "--git-dir", str(origin), "show", "strong-flag:flag.txt"],
                          capture_output=True, text=True).stdout
    assert signed == [{task: 1}, {}], signed
    ok, _, f = flag.verify(public_pem, text, "owner/sandbox")
    assert ok and f.state == "GO" and f.tasks == {}
    assert not flag.verify(public_pem, text, "owner/sandbox", task=task, gen=1)[0]
    events = [r[0] for r in app.store._x("SELECT event FROM journal").fetchall()]
    assert events.count("flag_superseded") == 1


def _flag_world(tmp_path, monkeypatch):
    """Ядро с настоящим флагом и «GitHub» в локальном репозитории."""
    import subprocess
    from core import flag
    app.store = Store(tmp_path / "db.sqlite")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    private_pem, public_pem = flag.generate_keypair()
    pem = tmp_path / "flag_private.pem"
    pem.write_bytes(private_pem)
    monkeypatch.setattr(app.S, "FLAG_REPO_DIR", tmp_path / "flagrepo")
    monkeypatch.setattr(app.S, "GIT_REMOTE", str(origin))
    monkeypatch.setattr(app.S, "FLAG_PRIVATE", pem)
    monkeypatch.setattr(app.S, "REPO", "owner/sandbox")

    def published():
        text = subprocess.run(["git", "--git-dir", str(origin), "show", "strong-flag:flag.txt"],
                              capture_output=True, text=True).stdout
        return flag.verify(public_pem, text, "owner/sandbox")[2]

    return published


def test_task_finished_during_flag_preparation(tmp_path, monkeypatch):
    """Задача 16 (решение GPT по PR #5): пока «ИДИ» с разрешением задачи собирается, задача переходит
    в финальный статус. Собранный флаг устарел — он не уходит; уходит «ИДИ» уже без этой задачи."""
    from core import flag
    published = _flag_world(tmp_path, monkeypatch)
    task, _ = app.store.create_task_limited("задача", 6)
    app.store.update_task(task, gen=1, status="в работе")
    rev = app.store.mode_rev()
    app.store.update_task(task, status="в работе")                 # нефинальный статус ревизию не трогает
    assert app.store.mode_rev() == rev
    real_sign, signed = flag.sign, []

    def sign(*a, **k):
        signed.append(dict(k.get("tasks") or {}))
        if len(signed) == 1:                                       # «ИДИ» с разрешением уже собран
            app.store.update_task(task, status="сдана на проверку")
        return real_sign(*a, **k)

    monkeypatch.setattr(flag, "sign", sign)
    app.publish_flag()
    assert signed == [{task: 1}, {}], signed
    f = published()
    assert f.state == "GO" and f.tasks == {}
    assert app.store.mode_rev() == rev + 1


def test_stop_retry_survives_a_superseded_attempt(tmp_path, monkeypatch):
    """Задача 17: первая попытка прервана сменой режима (Superseded), следующая — «СТОП» — один раз
    не дошла до GitHub. Повтор «СТОП» положен и после прерванной попытки: раньше счётчик был общий,
    и владелец получал «флаг не опубликован»."""
    from core import flagkeeper
    _flag_world(tmp_path, monkeypatch)
    app.store.apply_mode(10, "stop")
    calls = []

    def publish(*a, **k):
        calls.append(a[3])
        if len(calls) == 1:
            raise flagkeeper.Superseded("режим сменился")
        if len(calls) == 2:
            raise RuntimeError("git push: сбой сети")
        return "ok"

    monkeypatch.setattr(app.flagkeeper, "publish", publish)
    app.publish_flag()
    assert calls == ["STOP", "STOP", "STOP"], calls
    events = [r[0] for r in app.store._x("SELECT event FROM journal").fetchall()]
    assert events.count("flag_superseded") == 1 and events.count("flag_retry") == 1, events

def test_idempotent_create_is_atomic(tmp_path):
    db = tmp_path / "db.sqlite"
    stores = [Store(db) for _ in range(4)]
    out = _parallel(20, lambda i: stores[i % 4].create_task_limited("x", 6, key="turn:7:0", turn_id=7))
    assert {tid for tid, _ in out} == {"T-0001"}
    assert sorted(why for _, why in out) == [""] + ["existing"] * 19
    assert stores[0].used("tasks") == 1


def test_turn_tasks_survive_restart(tmp_path):
    """Ответ GPT на отчёт (п. 3): связь «задача ↔ ход» лежит в базе, перезапуск ядра её не теряет."""
    db = tmp_path / "db.sqlite"
    s = Store(db)
    s.create_task_limited("a" * 500, 6, key="turn:501:0", turn_id=501)
    s.create_task_limited("b", 6, key="turn:501:1", turn_id=501)
    s.create_task_limited("c", 6, key="turn:502:0", turn_id=502)
    s.create_task_limited("d", 6, key="upd:503")
    s.conn.close()
    again = Store(db)                                          # «перезапуск»: новое соединение, память пуста
    assert again.turn_tasks(501) == [["T-0001", "a" * 200], ["T-0002", "b"]]
    assert again.turn_tasks(502) == [["T-0003", "c"]] and again.turn_tasks(999) == []


def test_old_database_gets_new_columns(tmp_path):
    """База, созданная до этого патча (в таблице задач нет ключа и хода), открывается без потерь."""
    import sqlite3
    db = tmp_path / "db.sqlite"
    c = sqlite3.connect(db)
    c.executescript("""
        CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, text TEXT NOT NULL, status TEXT NOT NULL, gen INTEGER NOT NULL DEFAULT 0,
            session_url TEXT, pr_url TEXT, report TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
        INSERT INTO kv VALUES ('task_seq', '3');
        INSERT INTO tasks(id,text,status,created_at,updated_at) VALUES ('T-0003','старая','сдана на проверку',1,1);
    """)
    c.commit()
    c.close()
    s = Store(db)
    Store(db)                                                  # повторное открытие ничего не ломает
    assert s.task("T-0003")["text"] == "старая" and s.task("T-0003")["idem_key"] is None
    assert s.create_task_limited("новая", 6, key="upd:1") == ("T-0004", "")
    assert s.create_task_limited("новая", 6, key="upd:1") == ("T-0004", "existing")


def test_cancel_noise_filter():
    """«СТОП» отменяет процесс задачи: вместо трассировки DBOS — одна строка INFO."""
    import logging

    class DBOSAwaitedWorkflowCancelledError(Exception):
        def __init__(self, workflow_id):
            self.workflow_id = workflow_id

    def record(exc):
        try:
            raise exc
        except Exception:
            return logging.LogRecord("dbos", logging.ERROR, __file__, 1, "Exception encountered in background workflow:",
                                     (), sys.exc_info())

    f = app.CancelNoiseFilter()
    r = record(DBOSAwaitedWorkflowCancelledError("task-T-0001"))
    assert f.filter(r) and r.levelno == logging.INFO and r.exc_info is None
    assert "task-T-0001" in r.getMessage() and "штатно" in r.getMessage()
    for other in (DBOSAwaitedWorkflowCancelledError("upd-17"), RuntimeError("boom")):
        r = record(other)                                       # чужие ошибки остаются ошибками
        assert f.filter(r) and r.levelno == logging.ERROR and r.exc_info is not None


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
    session_id = ""            # заголовок X-Hermes-Session-Id в ответе
    sessions = {}              # путь → (код, тело)
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        extra = [("X-Hermes-Session-Id", _FakeHermes.session_id)] if _FakeHermes.session_id else []
        self._send(200, json.dumps(_FakeHermes.reply).encode(), extra)

    def do_GET(self):
        _FakeHermes.seen.append((self.path, self.headers.get("Authorization")))
        code, body = _FakeHermes.sessions.get(self.path, (404, b"{}"))
        self._send(code, body)


def test_hermes_error_inside_200_is_not_forwarded():
    import pytest
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHermes)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    h = clients.Hermes(f"http://127.0.0.1:{srv.server_address[1]}", "k")
    try:
        _FakeHermes.reply = {"model": "hermes-agent", "choices": [{"message": {"content": "Привет"}, "finish_reason": "stop"}]}
        assert h.chat([{"role": "user", "content": "x"}]) == ("Привет", "hermes-agent", False)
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


def test_hermes_real_model_from_session():
    """Этап А: в журнале ядра вместо модели писался псевдоним hermes-agent.
    Настоящая модель — в сеансе Hermes: заголовок X-Hermes-Session-Id → GET /api/sessions/{id}."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHermes)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    h = clients.Hermes(f"http://127.0.0.1:{srv.server_address[1]}", "k" * 16)
    ask = [{"role": "user", "content": "x"}]
    ok = json.dumps({"object": "hermes.session", "session": {"id": "api-0123456789abcdef", "model": "gpt-6-sol"}})
    try:
        _FakeHermes.reply = {"model": "hermes-agent",
                             "choices": [{"message": {"content": "Привет"}, "finish_reason": "stop"}]}
        _FakeHermes.session_id = "api-0123456789abcdef"
        _FakeHermes.sessions = {"/api/sessions/api-0123456789abcdef": (200, ok.encode())}
        _FakeHermes.seen = []
        assert h.chat(ask) == ("Привет", "gpt-6-sol", True)
        assert _FakeHermes.seen == [("/api/sessions/api-0123456789abcdef", "Bearer " + "k" * 16)]
        # справочный запрос не удался — ответ владельцу не теряется, модель помечена как псевдоним
        for broken in ((404, b"{}"), (200, b"not json"), (200, b'{"session": {"model": null}}'),
                       (200, b'{"session": "x"}'), (500, b"{}")):
            _FakeHermes.sessions = {"/api/sessions/api-0123456789abcdef": broken}
            assert h.chat(ask) == ("Привет", "hermes-agent", False), broken
        # номер сеанса с путём или мусором в адрес не подставляется
        for bad in ("../../etc/passwd", "a/b", "x" * 200, "..", "a b"):
            _FakeHermes.session_id, _FakeHermes.seen = bad, []
            assert h.chat(ask) == ("Привет", "hermes-agent", False)
            assert _FakeHermes.seen == [], bad
        # тело ответа — не JSON: это «Hermes недоступен», а не падение шага
        _FakeHermes.session_id, _FakeHermes.reply = "", ["не", "объект"]
        import pytest
        with pytest.raises(clients.HermesUnavailable):
            h.chat(ask)
    finally:
        _FakeHermes.session_id, _FakeHermes.sessions = "", {}
        srv.shutdown()
