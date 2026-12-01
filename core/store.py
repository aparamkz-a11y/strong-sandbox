"""Журнал и состояние ядра (SQLite). Основная память STRONG живёт здесь, а не в Hermes.

Все проверки лимитов и назначение владельца — одной транзакцией (BEGIN IMMEDIATE),
поэтому параллельные процессы не могут обойти лимит или назначить двух владельцев.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

ASTANA = timezone(timedelta(hours=5))
FINAL = ("сдана на проверку", "остановлена", "отказ запуска", "нет результата", "нет заявки",
         "нужна проверка", "лимит")
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS updates (
    update_id INTEGER PRIMARY KEY, chat_id INTEGER, chat_type TEXT, user_id INTEGER,
    text TEXT, received_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, text TEXT NOT NULL,
    model TEXT, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, text TEXT NOT NULL, status TEXT NOT NULL, gen INTEGER NOT NULL DEFAULT 0,
    session_url TEXT, pr_url TEXT, report TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    idem_key TEXT, turn_id INTEGER);
CREATE TABLE IF NOT EXISTS fire_log (
    task_id TEXT NOT NULL, gen INTEGER NOT NULL, state TEXT NOT NULL, kind TEXT, detail TEXT,
    session_url TEXT, status INTEGER, ts INTEGER NOT NULL, PRIMARY KEY (task_id, gen));
CREATE TABLE IF NOT EXISTS counters (
    day TEXT NOT NULL, name TEXT NOT NULL, value INTEGER NOT NULL, PRIMARY KEY (day, name));
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, event TEXT NOT NULL, data TEXT);
CREATE TABLE IF NOT EXISTS mode_log (
    update_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, stopped TEXT NOT NULL, applied INTEGER NOT NULL,
    ts INTEGER NOT NULL);
"""


def today() -> str:
    return datetime.now(ASTANA).strftime("%Y-%m-%d")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """База, созданная до ключа идемпотентности: добавить столбцы. Индекс — после столбцов.
        idem_key — ключ повтора (его формирует ядро), turn_id — ход разговора (update_id),
        в который Стронг поставил задачу. У задач без ключа idem_key пуст (NULL не мешает UNIQUE)."""
        with self.tx() as c:
            have = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
            for col, kind in (("idem_key", "TEXT"), ("turn_id", "INTEGER")):
                if col not in have:
                    c.execute(f"ALTER TABLE tasks ADD COLUMN {col} {kind}")
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS tasks_idem_key ON tasks(idem_key)")
            c.execute("CREATE INDEX IF NOT EXISTS tasks_turn_id ON tasks(turn_id)")

    def _x(self, sql: str, args: tuple = ()):
        with _lock:
            return self.conn.execute(sql, args)

    @contextmanager
    def tx(self):
        """Одна атомарная транзакция с блокировкой записи на всю базу."""
        with _lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    # --- kv ---
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self._x("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value) -> None:
        self._x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))

    def incr(self, key: str) -> int:
        with self.tx() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            value = int(row[0]) + 1 if row else 1
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, str(value)))
            return value

    # --- лимиты за сутки (по Астане) ---
    @staticmethod
    def _take(c, name: str, limit: int) -> bool:
        day = today()
        row = c.execute("SELECT value FROM counters WHERE day=? AND name=?", (day, name)).fetchone()
        used = row[0] if row else 0
        if used >= limit:
            return False
        c.execute("INSERT INTO counters(day,name,value) VALUES(?,?,1) "
                  "ON CONFLICT(day,name) DO UPDATE SET value=value+1", (day, name))
        return True

    def take(self, name: str, limit: int) -> bool:
        """Атомарно занять одну единицу суточного лимита. False — лимит исчерпан."""
        with self.tx() as c:
            return self._take(c, name, limit)

    def used(self, name: str) -> int:
        row = self._x("SELECT value FROM counters WHERE day=? AND name=?", (today(), name)).fetchone()
        return row[0] if row else 0

    # --- журнал ---
    def event(self, event: str, **data) -> None:
        self._x("INSERT INTO journal(ts,event,data) VALUES(?,?,?)",
                (int(time.time()), event, json.dumps(data, ensure_ascii=False)))

    # --- входящие Telegram: ровно один раз на update_id ---
    def save_update(self, update_id: int, chat_id: int, chat_type: str, user_id: int, text: str) -> bool:
        cur = self._x("INSERT OR IGNORE INTO updates(update_id,chat_id,chat_type,user_id,text,received_at) "
                      "VALUES(?,?,?,?,?,?)", (update_id, chat_id, chat_type, user_id, text, int(time.time())))
        return cur.rowcount == 1

    def get_update(self, update_id: int):
        return self._x("SELECT update_id,chat_id,chat_type,user_id,text FROM updates WHERE update_id=?",
                       (update_id,)).fetchone()

    # --- сопряжение: один владелец, ограниченные попытки ---
    def pair(self, user_id: int, chat_id: int, code: str, expected: str | None, expires_at: int,
             max_failures: int, now: int) -> str:
        """Возвращает: paired | wrong | expired | locked | already. Всё — одной транзакцией.
        Счётчик ошибок привязан к конкретному выданному коду: новый код из strong-login
        начинает с нуля, а заблокированный код остаётся заблокированным."""
        with self.tx() as c:
            if c.execute("SELECT 1 FROM kv WHERE key='owner_user_id'").fetchone():
                return "already"
            if not expected:
                return "locked"
            code_id = hashlib.sha256(f"{expected} {expires_at}".encode()).hexdigest()[:16]
            key = f"pair_failures:{code_id}"
            fails_row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            fails = int(fails_row[0]) if fails_row else 0
            if fails >= max_failures:
                return "locked"
            if now >= expires_at:
                return "expired"
            if code != expected:
                fails += 1
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(fails)))
                return "locked" if fails >= max_failures else "wrong"
            c.execute("INSERT INTO kv(key,value) VALUES('owner_user_id',?)", (str(user_id),))
            c.execute("INSERT INTO kv(key,value) VALUES('owner_chat_id',?)", (str(chat_id),))
            return "paired"

    # --- история разговора ---
    def add_history(self, role: str, text: str, model: str | None = None) -> None:
        self._x("INSERT INTO history(role,text,model,ts) VALUES(?,?,?,?)", (role, text, model, int(time.time())))

    def last_history(self, n: int) -> list[dict]:
        rows = self._x("SELECT role,text FROM history ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        return [{"role": r, "content": t} for r, t in reversed(rows)]

    # --- задачи ---
    @staticmethod
    def _stopped(c) -> bool:
        row = c.execute("SELECT value FROM kv WHERE key='stopped'").fetchone()
        return bool(row) and row[0] == "1"

    def create_task_limited(self, text: str, limit: int, key: str | None = None,
                            turn_id: int | None = None, allow_new: bool = True) -> tuple[str | None, str]:
        """Проверка повтора, «СТОП», суточного лимита и создание задачи — одной транзакцией.
        Возвращает (номер, ""), (номер, "existing") или (None, причина).

        Повтор — тот же текст в том же ходе разговора turn_id либо уже записанный ключ key с тем же
        текстом. Повтор возвращает прежний номер: второй задачи нет, лимит не тратится, «СТОП» не
        мешает (новой задачи не появляется).

        Ключ занят задачей с ДРУГИМ текстом — (None, "conflict"): после сбоя модель повторила ход
        в другом порядке или другими словами. Ядро не может знать, та ли это задача, поэтому ни
        новую не создаёт, ни чужой номер не возвращает.

        allow_new=False (ход восстанавливается после сбоя и уже ставил задачи) — возвращаются только
        прежние задачи; всё остальное — (None, "replay"): переформулированный повтор на свободном
        ключе не должен стать второй задачей. Новую задачу владелец поставит отдельным сообщением."""
        now = int(time.time())
        with self.tx() as c:
            row = None
            if turn_id is not None:
                row = c.execute("SELECT id FROM tasks WHERE turn_id=? AND text=? ORDER BY rowid LIMIT 1",
                                (turn_id, text)).fetchone()
            if not row and key:
                taken = c.execute("SELECT id, text FROM tasks WHERE idem_key=?", (key,)).fetchone()
                if taken and taken[1] != text:
                    return None, "conflict"
                row = taken
            if row:
                return row[0], "existing"
            if not allow_new:
                return None, "replay"
            if self._stopped(c):
                return None, "stopped"
            if not self._take(c, "tasks", limit):
                return None, "limit"
            row = c.execute("SELECT value FROM kv WHERE key='task_seq'").fetchone()
            seq = int(row[0]) + 1 if row else 1
            c.execute("INSERT INTO kv(key,value) VALUES('task_seq',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (str(seq),))
            task_id = f"T-{seq:04d}"
            c.execute("INSERT INTO tasks(id,text,status,created_at,updated_at,idem_key,turn_id) "
                      "VALUES(?,?,?,?,?,?,?)", (task_id, text, "создана", now, now, key, turn_id))
            return task_id, ""

    def apply_mode(self, update_id: int, kind: str) -> dict:
        """Команда владельца «стоп» или «продолжить» — одной транзакцией, без сети.

        Вызывается в потоке приёма Telegram сразу, в порядке прихода сообщений, поэтому порядок
        смены режима задаёт порядок команд, а не скорость GitHub и Telegram. Повторный вызов с тем
        же update_id (ядро упало и снова получило сообщение) ничего не меняет и возвращает прежний
        итог. Команда старее последней применённой режим не меняет (applied=0).
        Возвращает {"kind", "stopped": [номера задач], "applied": 0|1}."""
        if kind not in ("stop", "go"):
            raise ValueError("kind должен быть stop или go")
        marks = ",".join("?" * len(FINAL))
        with self.tx() as c:
            row = c.execute("SELECT kind, stopped, applied FROM mode_log WHERE update_id=?", (update_id,)).fetchone()
            if row:
                return {"kind": row[0], "stopped": json.loads(row[1]), "applied": row[2]}
            last = c.execute("SELECT value FROM kv WHERE key='mode_update_id'").fetchone()
            applied = int(not last or update_id > int(last[0]))
            ids: list[str] = []
            if applied and kind == "stop":
                c.execute("INSERT INTO kv(key,value) VALUES('stopped','1') ON CONFLICT(key) DO UPDATE SET value='1'")
                ids = [r[0] for r in c.execute(f"SELECT id FROM tasks WHERE status NOT IN ({marks})", FINAL)]
                c.execute(f"UPDATE tasks SET status='остановлена', updated_at=? WHERE status NOT IN ({marks})",
                          (int(time.time()), *FINAL))
            elif applied:
                c.execute("INSERT INTO kv(key,value) VALUES('stopped','0') ON CONFLICT(key) DO UPDATE SET value='0'")
            if applied:
                c.execute("INSERT INTO kv(key,value) VALUES('mode_update_id',?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(update_id),))
                self._bump_rev(c)
            c.execute("INSERT INTO mode_log(update_id,kind,stopped,applied,ts) VALUES(?,?,?,?,?)",
                      (update_id, kind, json.dumps(ids), applied, int(time.time())))
            return {"kind": kind, "stopped": ids, "applied": applied}

    @staticmethod
    def _bump_rev(c) -> None:
        c.execute("INSERT INTO kv(key,value) VALUES('mode_rev','1') "
                  "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")

    def mode_rev(self) -> int:
        """Ревизия режима: растёт при каждой смене режима, каждой остановке задач и каждом переходе
        задачи в финальный статус. Флаг, собранный при одной ревизии, не отправляется, если она
        успела смениться (даже GO → STOP → GO)."""
        return int(self.get("mode_rev", "0"))

    def mode_result(self, update_id: int) -> dict | None:
        row = self._x("SELECT kind, stopped, applied FROM mode_log WHERE update_id=?", (update_id,)).fetchone()
        return {"kind": row[0], "stopped": json.loads(row[1]), "applied": row[2]} if row else None

    def get_task_key(self, task_id: str) -> str | None:
        row = self._x("SELECT idem_key FROM tasks WHERE id=?", (task_id,)).fetchone()
        return row[0] if row else None

    def turn_tasks(self, turn_id: int) -> list[list[str]]:
        """Задачи, поставленные Стронгом за ход разговора turn_id: [[номер, начало текста], …].
        Связь «задача ↔ ход» лежит в базе, поэтому перезапуск ядра её не теряет."""
        rows = self._x("SELECT id, text FROM tasks WHERE turn_id=? ORDER BY rowid", (turn_id,)).fetchall()
        return [[tid, text[:200]] for tid, text in rows]

    def update_task(self, task_id: str, **fields) -> None:
        """Финальный статус снимает с задачи разрешение флага, поэтому в той же транзакции
        повышает ревизию режима: «ИДИ», собранный до этого, уже не уйдёт (задача 16)."""
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = ",".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))
            if fields.get("status") in FINAL:
                self._bump_rev(c)

    def task(self, task_id: str) -> dict | None:
        cur = self._x("SELECT * FROM tasks WHERE id=?", (task_id,))
        row = cur.fetchone()
        return dict(zip([c[0] for c in cur.description], row)) if row else None

    def tasks(self, limit: int = 10) -> list[dict]:
        cur = self._x("SELECT * FROM tasks ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def active_permissions(self) -> dict[str, int]:
        """Пары (задача, поколение), которым флаг разрешает работать."""
        marks = ",".join("?" * len(FINAL))
        rows = self._x(f"SELECT id, gen FROM tasks WHERE gen>0 AND status NOT IN ({marks})", FINAL).fetchall()
        return {tid: gen for tid, gen in rows}

    # --- запуски исполнителя: намерение записывается ДО отправки ---
    def fire_begin(self, task_id: str, gen: int, fire_limit: int) -> dict:
        """Возвращает {"action": "send"} или прежний итог. Повторный вызов после падения ядра
        между отправкой и записью итога даёт «исход неизвестен» и НЕ отправляет запрос снова."""
        with self.tx() as c:
            row = c.execute("SELECT state,kind,detail,session_url,status FROM fire_log WHERE task_id=? AND gen=?",
                            (task_id, gen)).fetchone()
            if row:
                state, kind, detail, url, status = row
                if state == "sending":
                    c.execute("UPDATE fire_log SET state='done', kind='unknown', detail=? WHERE task_id=? AND gen=?",
                              ("ядро прервалось во время запуска", task_id, gen))
                    return {"action": "result", "kind": "unknown", "detail": "ядро прервалось во время запуска",
                            "session_url": None, "status": None}
                return {"action": "result", "kind": kind, "detail": detail, "session_url": url, "status": status}
            trow = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not trow or trow[0] in FINAL or self._stopped(c):
                # Остановленную или завершённую задачу не запускаем и разрешения ей не выдаём.
                return {"action": "result", "kind": "rejected",
                        "detail": "задача остановлена, завершена или действует «СТОП»",
                        "session_url": None, "status": None}
            if not self._take(c, "fires", fire_limit):
                c.execute("INSERT INTO fire_log(task_id,gen,state,kind,detail,ts) VALUES(?,?,'done','rejected',?,?)",
                          (task_id, gen, "суточный лимит запусков исполнителя", int(time.time())))
                return {"action": "result", "kind": "rejected", "detail": "суточный лимит запусков исполнителя",
                        "session_url": None, "status": None}
            c.execute("INSERT INTO fire_log(task_id,gen,state,ts) VALUES(?,?,'sending',?)",
                      (task_id, gen, int(time.time())))
            c.execute("UPDATE tasks SET gen=?, status='запуск', updated_at=? WHERE id=?",
                      (gen, int(time.time()), task_id))
            return {"action": "send"}

    def fire_confirm(self, task_id: str, gen: int) -> bool:
        """Последняя проверка непосредственно перед отправкой: «СТОП» мог прийти после fire_begin.
        Если задача уже остановлена — запуск отменяется и записывается как отказ."""
        with self.tx() as c:
            trow = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if trow and trow[0] not in FINAL and not self._stopped(c):
                return True
            c.execute("UPDATE fire_log SET state='done', kind='rejected', detail=? WHERE task_id=? AND gen=?",
                      ("отменено: «СТОП» до отправки", task_id, gen))
            return False

    def stop_all(self) -> list[str]:
        """«СТОП» одной транзакцией: флаг режима и остановка всех незавершённых задач."""
        marks = ",".join("?" * len(FINAL))
        with self.tx() as c:
            c.execute("INSERT INTO kv(key,value) VALUES('stopped','1') ON CONFLICT(key) DO UPDATE SET value='1'")
            ids = [r[0] for r in c.execute(f"SELECT id FROM tasks WHERE status NOT IN ({marks})", FINAL)]
            c.execute(f"UPDATE tasks SET status='остановлена', updated_at=? WHERE status NOT IN ({marks})",
                      (int(time.time()), *FINAL))
            self._bump_rev(c)
            return ids

    def fire_end(self, task_id: str, gen: int, kind: str, detail: str, session_url: str | None,
                 status: int | None) -> None:
        with self.tx() as c:
            c.execute("UPDATE fire_log SET state='done', kind=?, detail=?, session_url=?, status=? "
                      "WHERE task_id=? AND gen=?", (kind, detail, session_url, status, task_id, gen))
            if session_url:
                c.execute("UPDATE tasks SET session_url=? WHERE id=?", (session_url, task_id))
