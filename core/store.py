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
         "нужна проверка", "лимит",
         # ЗАПУСК-1
         "сдана", "не сдано", "расхождение", "отменена", "ошибка", "истекло",
         # ПРОЕКТНЫЙ РЕЖИМ: поручение сверено с задачами проектов
         "дубль", "вопрос владельцу", "в проекте")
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
CREATE TABLE IF NOT EXISTS cards (task_id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS task_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, ts INTEGER NOT NULL, phase TEXT NOT NULL,
    data TEXT);
CREATE TABLE IF NOT EXISTS approvals (
    task_id TEXT NOT NULL, gen INTEGER NOT NULL, plan_hash TEXT NOT NULL, decision TEXT NOT NULL,
    update_id INTEGER, ts INTEGER NOT NULL, PRIMARY KEY (task_id, gen));
CREATE TABLE IF NOT EXISTS leases (slot TEXT PRIMARY KEY, job_id TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, update_id INTEGER NOT NULL, file_id TEXT NOT NULL, name TEXT NOT NULL,
    size INTEGER, path TEXT, sha256 TEXT, error TEXT, task_id TEXT, ts INTEGER NOT NULL,
    UNIQUE (update_id, file_id));
-- ПРОЕКТНЫЙ РЕЖИМ (только добавлением; старые таблицы не меняются)
-- файл — в задачу только с явной связью: номер сообщения Telegram у сообщения владельца (и на что оно ответ),
-- у сообщения бота «Файл получен» — сообщение владельца с файлом
CREATE TABLE IF NOT EXISTS msg_refs (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, update_id INTEGER NOT NULL, reply_to INTEGER,
    by_bot INTEGER NOT NULL, PRIMARY KEY (chat_id, message_id));
CREATE TABLE IF NOT EXISTS mandates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, version INTEGER NOT NULL, text TEXT NOT NULL,
    sha256 TEXT NOT NULL, status TEXT NOT NULL, created_at INTEGER NOT NULL, approved_at INTEGER,
    approved_update INTEGER, revoked_at INTEGER, UNIQUE (scope, version));
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, goal TEXT NOT NULL, repo TEXT NOT NULL, visibility TEXT NOT NULL,
    status TEXT NOT NULL, plan TEXT, plan_hash TEXT, mandate_id INTEGER, budget TEXT, stage_no INTEGER NOT NULL
    DEFAULT 0, source TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS stages (
    project_id TEXT NOT NULL, no INTEGER NOT NULL, title TEXT NOT NULL, branch TEXT NOT NULL, base_sha TEXT,
    head_sha TEXT, status TEXT NOT NULL, pr_url TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    PRIMARY KEY (project_id, no));
CREATE TABLE IF NOT EXISTS project_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, stage_no INTEGER NOT NULL, key TEXT NOT NULL,
    title TEXT NOT NULL, text TEXT NOT NULL, deps TEXT NOT NULL, criteria TEXT NOT NULL, status TEXT NOT NULL,
    task_id TEXT, attempts INTEGER NOT NULL DEFAULT 0, rewritten INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL,
    origin TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE (project_id, key));
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ref TEXT NOT NULL, text TEXT NOT NULL,
    verdict TEXT, project_id TEXT, task_ref TEXT, ts INTEGER NOT NULL, UNIQUE (source, ref));
"""


def today() -> str:
    return datetime.now(ASTANA).strftime("%Y-%m-%d")


class _Result:
    """Готовый результат запроса: строки, rowcount, lastrowid и description читаются сразу, под замком."""

    def __init__(self, cur: sqlite3.Cursor):
        self.description = cur.description
        self._rows = cur.fetchall()
        self.rowcount = cur.rowcount
        self.lastrowid = cur.lastrowid

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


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
            # ЗАПУСК-1: голосовые сообщения (номер файла Telegram, длительность, расшифровка).
            have_u = {r[1] for r in c.execute("PRAGMA table_info(updates)")}
            for col, kind in (("voice_file", "TEXT"), ("voice_sec", "INTEGER"), ("voice_text", "TEXT")):
                if col not in have_u:
                    c.execute(f"ALTER TABLE updates ADD COLUMN {col} {kind}")
            c.execute("CREATE INDEX IF NOT EXISTS task_log_task ON task_log(task_id)")
            self._migrate_msg_refs(c)

    @staticmethod
    def _migrate_msg_refs(c) -> None:
        """Р6 (ДОСТРОЙКА-1): номер сообщения Telegram уникален только внутри чата, и хранить нужно только переписку
        с владельцем. Старая таблица (ключ — только номер сообщения, записи и чужих чатов) копируется целиком
        в msg_refs_backup_r6, затем в новую переносятся только записи чата владельца (чат — из updates)."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(msg_refs)")}
        if "chat_id" in cols:
            return
        c.execute("DROP TABLE IF EXISTS msg_refs_backup_r6")
        c.execute("ALTER TABLE msg_refs RENAME TO msg_refs_backup_r6")
        c.execute("CREATE TABLE msg_refs (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                  "update_id INTEGER NOT NULL, reply_to INTEGER, by_bot INTEGER NOT NULL, "
                  "PRIMARY KEY (chat_id, message_id))")
        kv = dict(c.execute("SELECT key, value FROM kv WHERE key IN ('owner_user_id','owner_chat_id')").fetchall())
        owner, chat = kv.get("owner_user_id"), kv.get("owner_chat_id")
        if not owner or not chat:
            return
        # своё сообщение владельца: отправитель — владелец; сообщение бота: ответ на обновление владельца
        c.execute("INSERT OR IGNORE INTO msg_refs(chat_id,message_id,update_id,reply_to,by_bot) "
                  "SELECT u.chat_id, m.message_id, m.update_id, m.reply_to, m.by_bot FROM msg_refs_backup_r6 m "
                  "JOIN updates u ON u.update_id = m.update_id "
                  "WHERE CAST(u.chat_id AS TEXT) = ? AND CAST(u.user_id AS TEXT) = ? AND u.chat_type = 'private'",
                  (chat, owner))

    def _x(self, sql: str, args: tuple = ()) -> "_Result":
        # Строки результата читаются под тем же замком, что и запрос: соединение общее для потоков,
        # и чтение после отпускания замка пересекалось с чужими запросами (None или '' вместо значения).
        with _lock:
            return _Result(self.conn.execute(sql, args))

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

    # ================================================================ ЗАПУСК-1
    # --- голосовые сообщения ---
    def save_voice(self, update_id: int, file_id: str, seconds: int) -> None:
        self._x("UPDATE updates SET voice_file=?, voice_sec=? WHERE update_id=?", (file_id, int(seconds), update_id))

    def get_voice(self, update_id: int) -> dict | None:
        row = self._x("SELECT voice_file, voice_sec, voice_text FROM updates WHERE update_id=?",
                      (update_id,)).fetchone()
        if not row or not row[0]:
            return None
        return {"file": row[0], "sec": row[1] or 0, "text": row[2]}

    def set_voice_text(self, update_id: int, text: str) -> None:
        self._x("UPDATE updates SET voice_text=? WHERE update_id=?", (text, update_id))

    # --- закрытая карточка задачи и журнал переходов (в GitHub не уходят) ---
    def card(self, task_id: str) -> dict:
        row = self._x("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def card_update(self, task_id: str, **fields) -> dict:
        """Слить поля в карточку одной транзакцией. Возвращает карточку после изменения."""
        with self.tx() as c:
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            data.update(fields)
            c.execute("INSERT INTO cards(task_id,data,updated_at) VALUES(?,?,?) ON CONFLICT(task_id) "
                      "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                      (task_id, json.dumps(data, ensure_ascii=False), int(time.time())))
            return data

    def card_append(self, task_id: str, key: str, item) -> dict:
        with self.tx() as c:
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            data.setdefault(key, []).append(item)
            c.execute("INSERT INTO cards(task_id,data,updated_at) VALUES(?,?,?) ON CONFLICT(task_id) "
                      "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                      (task_id, json.dumps(data, ensure_ascii=False), int(time.time())))
            return data

    def log(self, task_id: str, phase: str, **data) -> None:
        self._x("INSERT INTO task_log(task_id,ts,phase,data) VALUES(?,?,?,?)",
                (task_id, int(time.time()), phase, json.dumps(data, ensure_ascii=False)))

    def task_log(self, task_id: str) -> list[dict]:
        rows = self._x("SELECT ts, phase, data FROM task_log WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        return [{"ts": ts, "phase": ph, **json.loads(d or "{}")} for ts, ph, d in rows]

    # --- вложения из Telegram (вид задачи «работа») ---
    def save_file(self, update_id: int, file_id: str, name: str, size: int) -> None:
        self._x("INSERT OR IGNORE INTO files(update_id,file_id,name,size,ts) VALUES(?,?,?,?,?)",
                (update_id, file_id, name, size, int(time.time())))

    def save_msg_ref(self, chat_id, message_id, update_id: int, reply_to=None, by_bot: bool = False) -> None:
        """Только переписка с владельцем (проверяет вызывающий): ключ — чат и номер сообщения (Р6)."""
        if isinstance(message_id, int) and isinstance(chat_id, int):
            self._x("INSERT OR IGNORE INTO msg_refs(chat_id,message_id,update_id,reply_to,by_bot) VALUES(?,?,?,?,?)",
                    (chat_id, message_id, update_id, reply_to if isinstance(reply_to, int) else None, int(by_bot)))

    def reply_target(self, update_id: int) -> int | None:
        """Сообщение владельца — ответ (reply) на сообщение с файлом или на сообщение бота о получении файла:
        номер обновления, в котором пришёл файл."""
        row = self._x("SELECT chat_id, reply_to FROM msg_refs WHERE update_id=? AND by_bot=0",
                      (update_id,)).fetchone()
        if not row or row[1] is None:
            return None
        t = self._x("SELECT update_id FROM msg_refs WHERE chat_id=? AND message_id=?", (row[0], row[1])).fetchone()
        return t[0] if t else None

    def attach_linked(self, task_id: str, update_ids: list[int], max_age: int) -> list[dict]:
        """Прикрепить к задаче ждущие файлы только из этих сообщений (подпись или ответ на сообщение с файлом)."""
        ids = [int(u) for u in update_ids if u is not None]
        if ids:
            marks = ",".join("?" * len(ids))
            with self.tx() as c:
                c.execute(f"UPDATE files SET task_id=? WHERE task_id IS NULL AND path IS NOT NULL AND ts>=? "
                          f"AND update_id IN ({marks})", (task_id, int(time.time()) - max_age, *ids))
        return self.task_files(task_id)

    def files_offer(self, task_id: str, ids: list[int], deadline: int) -> None:
        with self.tx() as c:
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            if not data.get("files_offer"):
                data["files_offer"] = {"ids": ids, "deadline": deadline, "answer": None}
                c.execute("INSERT INTO cards(task_id,data,updated_at) VALUES(?,?,?) ON CONFLICT(task_id) DO UPDATE "
                          "SET data=excluded.data, updated_at=excluded.updated_at",
                          (task_id, json.dumps(data, ensure_ascii=False), int(time.time())))

    def files_answer(self, task_id: str, answer: str, max_age: int) -> str:
        """Ответ на вопрос «Взять файл … в эту задачу?» одной транзакцией: yes | no — от владельца (только до
        срока), timeout — срок вышел (ставит ядро). Возвращает ok | late | already | none | stopped.
        «yes» прикрепляет предложенные файлы, если они ещё ждут (в другую задачу не ушли, сутки не прошли)."""
        now = int(time.time())
        with self.tx() as c:
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            offer = data.get("files_offer")
            if not offer:
                return "none"
            if offer.get("answer"):
                return "late" if offer["answer"] == "timeout" else "already"
            trow = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not trow or trow[0] in FINAL:
                return "stopped"
            late = answer != "timeout" and now > offer["deadline"]
            offer["answer"] = "timeout" if late else answer
            if offer["answer"] == "yes" and offer["ids"]:
                marks = ",".join("?" * len(offer["ids"]))
                c.execute(f"UPDATE files SET task_id=? WHERE task_id IS NULL AND path IS NOT NULL AND ts>=? "
                          f"AND id IN ({marks})", (task_id, now - max_age, *offer["ids"]))
            c.execute("UPDATE cards SET data=?, updated_at=? WHERE task_id=?",
                      (json.dumps(data, ensure_ascii=False), now, task_id))
            return "late" if late else ("timeout" if answer == "timeout" else "ok")

    def update_files(self, update_id: int) -> list[dict]:
        return self._files("WHERE update_id=? ORDER BY id", (update_id,))

    def file_saved(self, file_row_id: int, path: str, sha256: str, size: int) -> None:
        self._x("UPDATE files SET path=?, sha256=?, size=?, error=NULL WHERE id=?", (path, sha256, size, file_row_id))

    def file_failed(self, file_row_id: int, error: str) -> None:
        self._x("UPDATE files SET error=? WHERE id=?", (error[:200], file_row_id))

    def pending_files(self, max_age: int) -> list[dict]:
        """Загруженные файлы владельца, ещё не прикреплённые ни к одной задаче."""
        return self._files("WHERE task_id IS NULL AND path IS NOT NULL AND ts>=? ORDER BY id",
                           (int(time.time()) - max_age,))

    def attach_pending(self, task_id: str, max_age: int) -> list[dict]:
        """Прикрепить к задаче все ждущие файлы (одной транзакцией: второй задаче те же файлы не достанутся)."""
        with self.tx() as c:
            c.execute("UPDATE files SET task_id=? WHERE task_id IS NULL AND path IS NOT NULL AND ts>=?",
                      (task_id, int(time.time()) - max_age))
        return self.task_files(task_id)

    def task_files(self, task_id: str) -> list[dict]:
        return self._files("WHERE task_id=? ORDER BY id", (task_id,))

    def _files(self, where: str, args: tuple) -> list[dict]:
        cur = self._x(f"SELECT id, update_id, name, size, path, sha256, error, task_id FROM files {where}", args)
        return [dict(zip(("id", "update_id", "name", "size", "path", "sha256", "error", "task_id"), r))
                for r in cur.fetchall()]

    # --- разрешение владельца: привязано к версии плана (хешу) и к номеру запуска ---
    def await_approval(self, task_id: str, gen: int, plan_hash: str, kind: str) -> bool:
        """Задача ждёт разрешения на запуск gen. False — задача уже остановлена или завершена."""
        with self.tx() as c:
            trow = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not trow or trow[0] in FINAL or self._stopped(c):
                return False
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            data["awaiting"] = {"gen": gen, "plan_hash": plan_hash, "kind": kind, "since": int(time.time())}
            c.execute("INSERT INTO cards(task_id,data,updated_at) VALUES(?,?,?) ON CONFLICT(task_id) "
                      "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                      (task_id, json.dumps(data, ensure_ascii=False), int(time.time())))
            c.execute("UPDATE tasks SET status='ждёт разрешения', updated_at=? WHERE id=?", (int(time.time()), task_id))
            return True

    def decide(self, task_id: str, decision: str, hash_prefix: str | None, update_id: int) -> str:
        """Решение владельца «Запустить»/«Отмена». Всё — одной транзакцией.
        Возвращает: ok | no_task | not_waiting | stale | stopped | already.
        stale — кнопка от старой версии плана (хеш не совпадает с текущим ожиданием)."""
        if decision not in ("yes", "no"):
            raise ValueError("decision: yes или no")
        with self.tx() as c:
            trow = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not trow:
                return "no_task"
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            awaiting = (json.loads(row[0]) if row else {}).get("awaiting")
            if trow[0] != "ждёт разрешения" or not awaiting:
                return "not_waiting"
            if hash_prefix is not None and (len(hash_prefix) < 8
                                            or not awaiting["plan_hash"].startswith(hash_prefix)):
                return "stale"
            if decision == "yes" and self._stopped(c):
                return "stopped"
            if c.execute("SELECT 1 FROM approvals WHERE task_id=? AND gen=?", (task_id, awaiting["gen"])).fetchone():
                return "already"
            c.execute("INSERT INTO approvals(task_id,gen,plan_hash,decision,update_id,ts) VALUES(?,?,?,?,?,?)",
                      (task_id, awaiting["gen"], awaiting["plan_hash"], decision, update_id, int(time.time())))
            return "ok"

    def approval(self, task_id: str, gen: int) -> dict | None:
        row = self._x("SELECT plan_hash, decision, update_id, ts FROM approvals WHERE task_id=? AND gen=?",
                      (task_id, gen)).fetchone()
        return {"plan_hash": row[0], "decision": row[1], "update_id": row[2], "ts": row[3]} if row else None

    def waiting_tasks(self) -> list[str]:
        rows = self._x("SELECT id FROM tasks WHERE status='ждёт разрешения' ORDER BY rowid").fetchall()
        return [r[0] for r in rows]

    # --- запуск исполнителя: разрешение флага выдаётся только на время работы юнита ---
    def exec_begin(self, task_id: str, gen: int, fire_limit: int) -> str:
        """Последняя проверка перед запуском исполнителя (L1): задача жива, «СТОП» нет, разрешение
        владельца на этот запуск есть и совпадает с текущей версией плана; занимает суточный лимит
        запусков. Возвращает ok | stopped | no_approval | limit | replay."""
        with self.tx() as c:
            trow = c.execute("SELECT status, gen FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not trow or trow[0] in FINAL or self._stopped(c):
                return "stopped"
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            ap = c.execute("SELECT plan_hash, decision FROM approvals WHERE task_id=? AND gen=?",
                           (task_id, gen)).fetchone()
            if not ap or ap[1] != "yes" or ap[0] != data.get("plan_hash"):
                return "no_approval"
            if c.execute("SELECT 1 FROM fire_log WHERE task_id=? AND gen=?", (task_id, gen)).fetchone():
                c.execute("UPDATE tasks SET gen=?, status='исполнение', updated_at=? WHERE id=?",
                          (gen, int(time.time()), task_id))
                self._bump_rev(c)
                return "replay"      # запуск уже был записан (ядро перезапустилось) — лимит не тратим
            pid = data.get("project")
            if pid:                  # задача проекта: сначала суточный потолок запусков проекта (внутри общего)
                prow = c.execute("SELECT budget FROM projects WHERE id=?", (pid,)).fetchone()
                plimit = int((json.loads(prow[0] or "{}") if prow else {}).get("fires_per_day") or 0)
                used = c.execute("SELECT value FROM counters WHERE day=? AND name=?",
                                 (today(), f"p:{pid}:fires")).fetchone()
                if plimit and (used[0] if used else 0) >= plimit:
                    return "limit"
            if not self._take(c, "fires", fire_limit):
                return "limit"
            if pid:
                self._take(c, f"p:{pid}:fires", 10 ** 9)
            c.execute("INSERT INTO fire_log(task_id,gen,state,kind,detail,ts) VALUES(?,?,'done','ok','локальный исполнитель',?)",
                      (task_id, gen, int(time.time())))
            c.execute("UPDATE tasks SET gen=?, status='исполнение', updated_at=? WHERE id=?",
                      (gen, int(time.time()), task_id))
            self._bump_rev(c)
            return "ok"


    def exec_end(self, task_id: str) -> None:
        """Снять разрешение флага: исполнитель закончил (gen=0 — пары во флаге больше нет)."""
        with self.tx() as c:
            c.execute("UPDATE tasks SET gen=0, updated_at=? WHERE id=?", (int(time.time()), task_id))
            self._bump_rev(c)

    # --- слоты ролей: один юнит — одна работа ---
    def lease(self, slots: list[str], job_id: str) -> str | None:
        """Занять свободный слот под работу job_id. Если работа уже держит слот — вернуть его
        (ядро перезапустилось посреди работы)."""
        with self.tx() as c:
            row = c.execute("SELECT slot FROM leases WHERE job_id=?", (job_id,)).fetchone()
            if row:
                return row[0]
            busy = {r[0] for r in c.execute("SELECT slot FROM leases")}
            for s in slots:
                if s not in busy:
                    c.execute("INSERT INTO leases(slot,job_id,ts) VALUES(?,?,?)", (s, job_id, int(time.time())))
                    return s
            return None

    def release(self, job_id: str) -> None:
        self._x("DELETE FROM leases WHERE job_id=?", (job_id,))

    def leases(self) -> dict[str, str]:
        return {s: j for s, j in self._x("SELECT slot, job_id FROM leases").fetchall()}

    def recent_tasks(self, n: int = 8, project: str | None = None) -> list[dict]:
        """Последние задачи для карточки совета: номер, статус, ветка, кратко.
        Знания других проектов не передаются (PR (2)): совету задачи проекта project — задачи чужих проектов
        не показываются; совету обычной задачи (project=None) — задачи закрытых проектов не показываются."""
        out = []
        vis: dict[str, str] = {}
        for t in self.tasks(max(n * 5, 40)):
            if len(out) >= n:
                break
            card = self.card(t["id"])
            q = card.get("project")
            if q and project and q != project:
                continue
            if q and not project:
                if q not in vis:
                    vis[q] = (self.project(q) or {}).get("visibility", "private")
                if vis[q] != "public":
                    continue
            item = {"id": t["id"], "status": t["status"], "branch": card.get("branch"),
                    "summary": card.get("result_summary") or "", "accepted": bool(card.get("accepted"))}
            if card.get("kind") == "work":     # «работа»: ветки нет, есть файлы результата
                item.update(kind="work", branch=None, result_files=card.get("work_files") or [])
            out.append(item)
        return out

    def release_dead_leases(self) -> list[str]:
        """Освободить слоты, чьи работы уже не идут: при «СТОП» (все юниты погашены) — все;
        иначе — работы завершённых задач и расшифровки голоса (их процесс начнёт заново)."""
        marks = ",".join("?" * len(FINAL))
        with self.tx() as c:
            if self._stopped(c):
                rows = c.execute("SELECT job_id FROM leases").fetchall()
            else:
                final = {r[0] for r in c.execute(f"SELECT id FROM tasks WHERE status IN ({marks})", FINAL)}
                rows = [(j,) for (j,) in c.execute("SELECT job_id FROM leases")
                        if j.startswith("voice-") or j[:6] in final]
            for (j,) in rows:
                c.execute("DELETE FROM leases WHERE job_id=?", (j,))
            return [j for (j,) in rows]

    # ================================================================ ПРОЕКТНЫЙ РЕЖИМ
    # --- мандаты: общий (scope «general») и мандат проекта (scope «project:P-001») ---
    def mandate_put(self, scope: str, text: str) -> dict:
        """Текст мандата — новой версией, если такого текста ещё нет; иначе — существующая версия."""
        h = hashlib.sha256(text.encode()).hexdigest()
        with self.tx() as c:
            row = c.execute("SELECT id FROM mandates WHERE scope=? AND sha256=? ORDER BY version DESC",
                            (scope, h)).fetchone()
            if not row:
                v = (c.execute("SELECT MAX(version) FROM mandates WHERE scope=?", (scope,)).fetchone()[0] or 0) + 1
                c.execute("INSERT INTO mandates(scope,version,text,sha256,status,created_at) VALUES(?,?,?,?,?,?)",
                          (scope, v, text, h, "ждёт", int(time.time())))
                row = c.execute("SELECT id FROM mandates WHERE scope=? AND version=?", (scope, v)).fetchone()
        return self.mandate(row[0])

    def mandate(self, mid: int) -> dict | None:
        row = self._x("SELECT id,scope,version,text,sha256,status,approved_at,revoked_at FROM mandates WHERE id=?",
                      (mid,)).fetchone()
        keys = ("id", "scope", "version", "text", "sha256", "status", "approved_at", "revoked_at")
        return dict(zip(keys, row)) if row else None

    def mandate_active(self, scope: str) -> dict | None:
        row = self._x("SELECT id FROM mandates WHERE scope=? AND status='действует' ORDER BY version DESC",
                      (scope,)).fetchone()
        return self.mandate(row[0]) if row else None

    def mandate_approve(self, mid: int, hash_prefix: str | None, update_id: int | None) -> str:
        """Утверждение кнопкой владельца: ok | no | stale (текст не тот) | already. Прежняя версия того же
        мандата заменяется («заменён»)."""
        with self.tx() as c:
            row = c.execute("SELECT scope, sha256, status FROM mandates WHERE id=?", (mid,)).fetchone()
            if not row:
                return "no"
            scope, h, status = row
            if hash_prefix and not h.startswith(hash_prefix.lower()):
                return "stale"
            if status == "действует":
                return "already"
            if status != "ждёт":
                return "stale"
            now = int(time.time())
            c.execute("UPDATE mandates SET status='заменён', revoked_at=? WHERE scope=? AND status='действует'",
                      (now, scope))
            c.execute("UPDATE mandates SET status='действует', approved_at=?, approved_update=? WHERE id=?",
                      (now, update_id, mid))
            return "ok"

    def mandates_revoke(self) -> list[str]:
        """«Отозвать мандат»: все действующие мандаты — отозваны; снова кнопка на каждую задачу."""
        with self.tx() as c:
            rows = [r[0] for r in c.execute("SELECT scope FROM mandates WHERE status='действует'")]
            c.execute("UPDATE mandates SET status='отозван', revoked_at=? WHERE status='действует'",
                      (int(time.time()),))
            return rows

    def migrate_rewritten(self) -> int:
        """Один раз: задачи проекта, созданные советом до правки 12.12 (origin 'rewrite', rewritten=0), получают
        rewritten=1 — прежний смысл «круг совета на неё уже потрачен» сохраняется."""
        with self.tx() as c:
            if c.execute("SELECT 1 FROM kv WHERE key='ptask_rewritten_v2'").fetchone():
                return 0
            n = c.execute("UPDATE project_tasks SET rewritten=1 WHERE origin='rewrite' AND rewritten=0").rowcount
            c.execute("INSERT INTO kv(key,value) VALUES('ptask_rewritten_v2','1')")
            return n

    def task_by_key(self, key: str) -> dict | None:
        """Задача, занявшая ключ повтора (id, статус) — или None."""
        row = self._x("SELECT id, status FROM tasks WHERE idem_key=?", (key,)).fetchone()
        return {"id": row[0], "status": row[1]} if row else None

    def mark_flow_v2(self) -> int:
        """Номер первой задачи с ходом ПРОЕКТНОГО РЕЖИМА (сверка с проектами, мандат, пересчёт формул).
        Записывается один раз, при первом запуске новой версии ядра: задачи, которые уже шли, продолжают
        прежним порядком шагов (их процессы восстанавливаются по записанным шагам)."""
        with self.tx() as c:
            row = c.execute("SELECT value FROM kv WHERE key='flow_v2_from'").fetchone()
            if row:
                return int(row[0])
            seq = c.execute("SELECT value FROM kv WHERE key='task_seq'").fetchone()
            first = (int(seq[0]) if seq else 0) + 1
            c.execute("INSERT INTO kv(key,value) VALUES('flow_v2_from',?)", (str(first),))
            return first

    def flow_v2(self, task_id: str) -> bool:
        first = self.get("flow_v2_from")
        try:
            return first is None or int(task_id.split("-", 1)[1]) >= int(first)
        except (ValueError, IndexError):
            return True

    def auto_approve(self, task_id: str, gen: int, plan_hash: str, source: str) -> bool:
        """Разрешение запуска без кнопки (по мандату или доработка по одобренному плану) — та же запись
        approvals, что и от кнопки: флаг и последняя проверка перед запуском (exec_begin) не меняются."""
        with self.tx() as c:
            trow = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not trow or trow[0] in FINAL or self._stopped(c):
                return False
            row = c.execute("SELECT data FROM cards WHERE task_id=?", (task_id,)).fetchone()
            data = json.loads(row[0]) if row else {}
            if data.get("plan_hash") != plan_hash:
                return False
            c.execute("INSERT OR IGNORE INTO approvals(task_id,gen,plan_hash,decision,update_id,ts) "
                      "VALUES(?,?,?,?,NULL,?)", (task_id, gen, plan_hash, "yes", int(time.time())))
            data.setdefault("auto_approved", {})[str(gen)] = source
            c.execute("UPDATE cards SET data=?, updated_at=? WHERE task_id=?",
                      (json.dumps(data, ensure_ascii=False), int(time.time()), task_id))
            return True

    # --- проекты, этапы, задачи проекта ---
    def project_create(self, name: str, goal: str, repo: str, visibility: str, source: str) -> str:
        with self.tx() as c:
            n = c.execute("SELECT COUNT(*) FROM projects").fetchone()[0] + 1
            pid = f"P-{n:03d}"
            now = int(time.time())
            c.execute("INSERT INTO projects(id,name,goal,repo,visibility,status,source,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?)", (pid, name, goal, repo, visibility, "совет", source, now, now))
            return pid

    _PCOLS = ("id", "name", "goal", "repo", "visibility", "status", "plan", "plan_hash", "mandate_id", "budget",
              "stage_no", "source", "created_at", "updated_at")

    def project(self, pid: str) -> dict | None:
        row = self._x(f"SELECT {','.join(self._PCOLS)} FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            return None
        p = dict(zip(self._PCOLS, row))
        for k in ("plan", "budget"):
            p[k] = json.loads(p[k]) if p[k] else None
        return p

    def projects(self, statuses: tuple | None = None) -> list[dict]:
        ids = [r[0] for r in self._x("SELECT id FROM projects ORDER BY id").fetchall()]
        out = [self.project(i) for i in ids]
        return [p for p in out if p and (statuses is None or p["status"] in statuses)]

    def project_update(self, pid: str, **fields) -> None:
        if not fields:
            return
        for k in ("plan", "budget"):
            if k in fields and not isinstance(fields[k], (str, type(None))):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE projects SET {cols}, updated_at=? WHERE id=?", (*fields.values(), int(time.time()), pid))

    def stage_put(self, pid: str, no: int, title: str, branch: str, base_sha: str) -> None:
        now = int(time.time())
        self._x("INSERT OR IGNORE INTO stages(project_id,no,title,branch,base_sha,head_sha,status,created_at,"
                "updated_at) VALUES(?,?,?,?,?,?,?,?,?)", (pid, no, title, branch, base_sha, base_sha, "идёт", now, now))

    _SCOLS = ("project_id", "no", "title", "branch", "base_sha", "head_sha", "status", "pr_url")

    def stage(self, pid: str, no: int) -> dict | None:
        row = self._x(f"SELECT {','.join(self._SCOLS)} FROM stages WHERE project_id=? AND no=?", (pid, no)).fetchone()
        return dict(zip(self._SCOLS, row)) if row else None

    def stage_update(self, pid: str, no: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE stages SET {cols}, updated_at=? WHERE project_id=? AND no=?",
                (*fields.values(), int(time.time()), pid, no))

    def ptask_add(self, pid: str, stage_no: int, key: str, title: str, text: str, deps: list, criteria: list,
                  source: str, origin: str, status: str = "ждёт") -> bool:
        now = int(time.time())
        r = self._x("INSERT OR IGNORE INTO project_tasks(project_id,stage_no,key,title,text,deps,criteria,status,"
                    "source,origin,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, stage_no, key, title, text, json.dumps(deps, ensure_ascii=False),
                     json.dumps(criteria, ensure_ascii=False), status, source, origin, now, now))
        return r.rowcount == 1

    _TCOLS = ("id", "project_id", "stage_no", "key", "title", "text", "deps", "criteria", "status", "task_id",
              "attempts", "rewritten", "source", "origin")

    def ptasks(self, pid: str, stage_no: int | None = None) -> list[dict]:
        q = f"SELECT {','.join(self._TCOLS)} FROM project_tasks WHERE project_id=?"
        args: tuple = (pid,)
        if stage_no is not None:
            q += " AND stage_no=?"
            args += (stage_no,)
        out = []
        for row in self._x(q + " ORDER BY id", args).fetchall():
            t = dict(zip(self._TCOLS, row))
            t["deps"], t["criteria"] = json.loads(t["deps"]), json.loads(t["criteria"])
            out.append(t)
        return out

    def ptask_by_task(self, task_id: str) -> dict | None:
        row = self._x("SELECT project_id, key FROM project_tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            return None
        return next((t for t in self.ptasks(row[0]) if t["key"] == row[1]), None)

    def ptask_update(self, pid: str, key: str, **fields) -> None:
        for k in ("deps", "criteria"):
            if k in fields:
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE project_tasks SET {cols}, updated_at=? WHERE project_id=? AND key=?",
                (*fields.values(), int(time.time()), pid, key))

    # --- входящие поручения (единый вход: Telegram сейчас, другие источники — позже) ---
    def order_add(self, source: str, ref: str, text: str) -> tuple[int, bool]:
        """(номер, новое ли). Повтор того же поручения из того же источника не создаёт второго."""
        with self.tx() as c:
            row = c.execute("SELECT id FROM orders WHERE source=? AND ref=?", (source, ref)).fetchone()
            if row:
                return row[0], False
            c.execute("INSERT INTO orders(source,ref,text,ts) VALUES(?,?,?,?)", (source, ref, text, int(time.time())))
            return c.execute("SELECT id FROM orders WHERE source=? AND ref=?", (source, ref)).fetchone()[0], True

    def order_update(self, oid: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE orders SET {cols} WHERE id=?", (*fields.values(), oid))

    def stop_project(self, pid: str) -> list[str]:
        """«Стоп <проект>» одной транзакцией: проект — «остановлен», его незавершённые задачи — «остановлена».
        Остальные задачи и проекты не затрагиваются."""
        marks = ",".join("?" * len(FINAL))
        with self.tx() as c:
            c.execute("UPDATE projects SET status='остановлен', updated_at=? WHERE id=?", (int(time.time()), pid))
            mine = [r[0] for r in c.execute("SELECT task_id FROM project_tasks WHERE project_id=? AND task_id IS NOT NULL",
                                            (pid,))]
            mine += [r[0] for r in c.execute("SELECT task_id FROM cards WHERE json_extract(data,'$.project')=?",
                                             (pid,))]
            ids = sorted({t for t in mine if t and c.execute(
                f"SELECT 1 FROM tasks WHERE id=? AND status NOT IN ({marks})", (t, *FINAL)).fetchone()})
            for t in ids:
                c.execute("UPDATE tasks SET status='остановлена', updated_at=? WHERE id=?", (int(time.time()), t))
            self._bump_rev(c)
            return ids

    def find_project(self, name: str, statuses: tuple) -> dict | None:
        n = " ".join((name or "").lower().split())
        for p in self.projects(statuses):
            if n in (p["id"].lower(), " ".join(p["name"].lower().split())):
                return p
        return None

