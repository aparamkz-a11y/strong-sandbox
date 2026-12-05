#!/usr/bin/env python3
"""Технические хуки облачных сеансов STRONG. Только стандартная библиотека + git + openssl.

Режимы (аргумент командной строки):
  local   — ЗАПУСК-1, PreToolUse ролей на сервере STRONG (подключается управляемыми настройками
            Claude Code, файл root). Флаг читается из локального файла ядра (STRONG_FLAG_FILE),
            подпись проверяется открытым ключом из каталога root (STRONG_PUBKEY_FILE). Задача и
            запуск — из окружения юнита (STRONG_TASK_ID, STRONG_GEN); роль architect работает при
            любом «ИДИ» без «СТОП». Проверка — перед каждым действием, без памяти о прошлой.
            Каждое решение дописывается в журнал действий (STRONG_ACTION_LOG, только дописывание).
  session — SessionStart: сообщает, что хуки активны.
  claim   — UserPromptSubmit: если в задании есть STRONG_TASK_ID=... и STRONG_GEN=..., проверяет, что флаг
            разрешает эту задачу и это поколение запуска, и атомарно закрепляет её за сеансом веткой
            claude/strong-claim-<номер>-g<поколение>. Вторая заявка отклоняется GitHub — сеанс блокируется.
  pretool — PreToolUse: перед каждым действием проверяет подписанный флаг «СТОП/ИДИ» и что в нём
            по-прежнему разрешена именно задача и поколение этого сеанса. Сеанс без задачи STRONG
            блокируется. После «СТОП» → «Продолжить» старые сеансы не оживают: их задач во флаге нет.
            Удачная проверка помнится CHECK_EVERY секунд только для чтения и правки файлов
            в песочнице (список LOCAL_TOOLS). Перед любой командой терминала и перед любым другим
            инструментом (сеть, MCP, подагенты, всё незнакомое) флаг читается заново.

Правило: любая неясность (нет флага, подпись неверна, флаг устарел, нет связи с репозиторием,
хук не уложился во время или упал) — действие блокируется. Запаса «связи нет, но недавно было
можно» нет. Claude Code при сбое хука по умолчанию действие РАЗРЕШАЕТ (код выхода не 0 и не 2,
истёкшее время), поэтому хук сам ловит любую свою ошибку и выходит с кодом 2, а в
.claude/settings.json стоит "onFailure": "block".

Чего хук не может: остановить команду, которая уже выполняется (он срабатывает только перед
действием). Хук — первая линия обороны, не абсолютная гарантия: сеанс с терминалом теоретически
может испортить свою копию хука. Гарантию дают защита main и отсутствие у исполнителей ключей
со слиянием.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

HEADER = "STRONG-FLAG v2"
CHECK_EVERY = 5       # удачная проверка помнится 5 секунд (было 30: задача из 8 шагов за 27 с проходила мимо)
# Действия только с файлами внутри песочницы. Всё, чего в списке нет, — со свежей проверкой флага:
# список разрешённого конечен, а список опасного пополнялся бы вечно.
LOCAL_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "Edit", "MultiEdit", "Write", "NotebookEdit",
                         "NotebookRead", "TodoWrite", "TodoRead"})
FETCH_TRIES = 2       # одна повторная попытка: секундный сбой сети не должен обрывать задачу
FETCH_TIMEOUT = 12
# Свой срок хука меньше срока из .claude/settings.json (60 и 90 с): выйти с кодом 2 раньше,
# чем Claude Code прервёт хук по времени.
BUDGET = {"pretool": 45, "claim": 75, "session": 20, "local": 20}
CLOCK_SKEW = 60
FLAG_REF = "refs/heads/strong-flag"
TASK_RE = re.compile(r"STRONG_TASK_ID=([A-Za-z0-9][A-Za-z0-9-]{2,39})")
GEN_RE = re.compile(r"STRONG_GEN=([1-9][0-9]{0,3})")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def git(*args: str, timeout: int = 20) -> subprocess.CompletedProcess:
    """Зависшая команда git — это отказ (код 124), а не исключение."""
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["git", *args], 124, "", "git не ответил вовремя")


def repo_name() -> str:
    url = git("config", "--get", "remote.origin.url").stdout.strip()
    url = url[:-4] if url.endswith(".git") else url
    parts = re.split(r"[/:]", url)
    return "/".join(parts[-2:]) if len(parts) >= 2 else url


LOCAL_STATE: str | None = None    # режим local: без git в рабочей папке роли


def state_path() -> str:
    if LOCAL_STATE:
        return LOCAL_STATE
    key = hashlib.sha256((os.getcwd() + repo_name()).encode()).hexdigest()[:12]
    return os.path.join(tempfile.gettempdir(), f"strong-guard-{key}.json")


def load_state() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    tmp = state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, state_path())


def log(msg: str) -> None:
    try:
        with open(os.path.join(tempfile.gettempdir(), "strong-guard.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def verify_signature(pubkey_pem: str, payload: bytes, signature_b64: str) -> bool:
    import base64
    try:
        sig = base64.b64decode(signature_b64, validate=True)
    except Exception:
        return False
    with tempfile.TemporaryDirectory() as d:
        paths = {}
        for name, data in (("pub.pem", pubkey_pem.encode()), ("payload", payload), ("sig", sig)):
            paths[name] = os.path.join(d, name)
            with open(paths[name], "wb") as f:
                f.write(data)
        r = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", paths["pub.pem"],
             "-rawin", "-in", paths["payload"], "-sigfile", paths["sig"]],
            capture_output=True, timeout=15)
        return r.returncode == 0


def check_flag_text(text: str, pubkey_pem: str, repo: str, now: int, min_seq: int,
                    task: str | None, gen: int | None):
    """Та же логика, что core/flag.py::verify. Возвращает (ok, причина, seq, exp)."""
    lines = text.strip().split("\n")
    if len(lines) != 3 or lines[0] != HEADER:
        return False, "неверный формат флага", None, None
    payload = lines[1].encode()
    if not verify_signature(pubkey_pem, payload, lines[2]):
        return False, "подпись неверна", None, None
    try:
        d = json.loads(payload)
        seq, iat, exp, state, frepo = int(d["seq"]), int(d["iat"]), int(d["exp"]), d["state"], d["repo"]
        tasks = {str(k): int(v) for k, v in dict(d["tasks"]).items()}
    except Exception:
        return False, "повреждённое содержимое", None, None
    canonical = json.dumps({"state": state, "seq": seq, "iat": iat, "exp": exp, "repo": frepo,
                            "tasks": tasks}, sort_keys=True, separators=(",", ":")).encode()
    if canonical != payload:
        return False, "содержимое не в каноническом виде", None, None
    if frepo != repo:
        return False, "флаг от другого репозитория", seq, exp
    if seq < min_seq:
        return False, "старый флаг (повтор)", seq, exp
    if iat > now + CLOCK_SKEW:
        return False, "флаг из будущего", seq, exp
    if state == "STOP":
        return False, "СТОП владельца", seq, exp
    if state != "GO":
        return False, "неизвестное состояние", seq, exp
    if exp <= now:
        return False, "разрешение истекло", seq, exp
    if task == "*":
        return True, "ИДИ", seq, exp      # архитектор: только «ИДИ» без «СТОП»
    if task is None or tasks.get(task) != gen:
        return False, "задача или поколение запуска не разрешены", seq, exp
    return True, "ИДИ", seq, exp


def fetch_flag(state: dict) -> tuple[str | None, str | None, str]:
    """Свежий флаг из ветки strong-flag и открытый ключ из main."""
    refspecs = [f"+{FLAG_REF}:refs/strong/flag"]
    if not state.get("pubkey"):
        refspecs.append("+refs/heads/main:refs/strong/main")
    for attempt in range(FETCH_TRIES):
        r = git("fetch", "-q", "--no-tags", "origin", *refspecs, timeout=FETCH_TIMEOUT)
        if r.returncode == 0:
            break
        if attempt + 1 < FETCH_TRIES:
            time.sleep(1)
    else:
        return None, None, "нет связи с репозиторием или нет ветки флага"
    pubkey = state.get("pubkey")
    if not pubkey:
        p = git("show", "refs/strong/main:.strong/flag_pubkey.pem")
        if p.returncode != 0 or "BEGIN PUBLIC KEY" not in p.stdout:
            return None, None, "нет открытого ключа в main"
        pubkey = p.stdout
        state["pubkey"] = pubkey
    f = git("show", "refs/strong/flag:flag.txt")
    if f.returncode != 0:
        return None, pubkey, "нет файла флага"
    return f.stdout, pubkey, ""


def needs_fresh_check(data: dict) -> bool:
    """Действие, перед которым флаг читается заново, без памяти о прошлой проверке.
    Это всё, кроме чтения и правки файлов песочницы: любая команда терминала, сеть, MCP,
    подагенты, незнакомый инструмент, вызов без имени инструмента."""
    return str(data.get("tool_name") or "") not in LOCAL_TOOLS


def guard(now: int | None = None, task: str | None = None, gen: int | None = None,
          fresh: bool = False) -> tuple[bool, str]:
    """Проверка флага для задачи этого сеанса (task/gen берутся из заявки, если не заданы).
    fresh=True — не верить недавней проверке, прочитать флаг заново."""
    now = int(time.time()) if now is None else now
    state = load_state()
    if task is None:
        task, gen = state.get("task"), state.get("gen")
    if not task:
        return False, "сеанс без задачи STRONG"
    if (not fresh and state.get("ok") and state.get("ok_for") == [task, gen]
            and now - state.get("checked_at", 0) < CHECK_EVERY and now < state.get("exp", 0)):
        return True, "ИДИ (недавно проверено)"
    text, pubkey, err = fetch_flag(state)
    if err:
        # Нет связи — запрет. Прошлое разрешение не продлевается: «СТОП» мог прийти только что.
        state.update(ok=False, checked_at=now, reason=err)
        save_state(state)
        return False, err
    ok, reason, seq, exp = check_flag_text(text, pubkey, repo_name(), now, int(state.get("max_seq", 0)),
                                           task, gen)
    if seq is not None and ok:
        state["max_seq"] = max(int(state.get("max_seq", 0)), seq)
    if seq is not None and reason in ("СТОП владельца", "задача или поколение запуска не разрешены"):
        state["max_seq"] = max(int(state.get("max_seq", 0)), seq)
    state.update(ok=ok, ok_for=[task, gen] if ok else None, checked_at=now, exp=exp if ok else 0,
                 reason=reason)
    save_state(state)
    return ok, reason


def block(message: str) -> None:
    log(f"БЛОК: {message}")
    print(message, file=sys.stderr)
    sys.exit(2)


def mode_pretool() -> None:
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    fresh = needs_fresh_check(data)
    ok, reason = guard(fresh=fresh)
    log(f"pretool{' (заново)' if fresh else ''}: {reason}")
    if not ok:
        block(f"STRONG: действие запрещено ({reason}). Ничего не меняй, не коммить и не пушь. "
              f"Заверши работу и сообщи: «Остановлено флагом STRONG: {reason}».")


def mode_claim() -> None:
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    prompt = data.get("prompt") or ""
    m, g = TASK_RE.search(prompt), GEN_RE.search(prompt)
    if not m:
        sys.exit(0)  # без задачи STRONG: любое действие всё равно заблокирует pretool
    task = m.group(1)
    if not g:
        block(f"STRONG: в задании {task} нет поколения запуска.")
    gen = int(g.group(1))
    ok, reason = guard(task=task, gen=gen, fresh=True)
    if not ok:
        block(f"STRONG: задача {task} (поколение {gen}) не начата ({reason}).")
    session = str(data.get("session_id") or "unknown")[:80]
    env = dict(os.environ, GIT_AUTHOR_NAME="strong-claim", GIT_AUTHOR_EMAIL="strong@invalid",
               GIT_COMMITTER_NAME="strong-claim", GIT_COMMITTER_EMAIL="strong@invalid")
    c = subprocess.run(["git", "commit-tree", EMPTY_TREE, "-m",
                        f"claim {task} g{gen} session {session} at {int(time.time())}"],
                       capture_output=True, text=True, env=env, timeout=20)
    if c.returncode != 0:
        block(f"STRONG: не удалось подготовить заявку на {task}.")
    sha = c.stdout.strip()
    ref = f"refs/heads/claude/strong-claim-{task}-g{gen}"
    p = git("push", "-q", "origin", f"{sha}:{ref}", timeout=40)
    if p.returncode != 0:
        exists = git("ls-remote", "origin", ref).stdout.strip()
        if exists:
            block(f"STRONG: задача {task} уже выполняется другим сеансом. Ничего не делай и заверши работу.")
        block(f"STRONG: не удалось закрепить задачу {task} (нет связи). Ничего не делай и заверши работу.")
    st = load_state()
    st.update(task=task, gen=gen)
    save_state(st)
    log(f"claim: {task} g{gen} закреплена за {session}")
    print(f"STRONG: задача {task} (поколение {gen}) закреплена за этим сеансом.")
    sys.exit(0)


def mode_session() -> None:
    log("session: хуки STRONG активны")
    print("STRONG: хуки песочницы активны. Без задачи STRONG и разрешения ядра любые действия блокируются.")
    sys.exit(0)


def action_log(record: dict) -> None:
    path = os.environ.get("STRONG_ACTION_LOG", "")
    if not path:
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            os.write(fd, (json.dumps(record, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def mode_local() -> None:
    """ЗАПУСК-1: локальный подписанный флаг. Любая неясность — запрет (код 2)."""
    global LOCAL_STATE
    LOCAL_STATE = os.path.join(tempfile.gettempdir(), "strong-guard-local.json")
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    tool = str(data.get("tool_name") or "")
    tin = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    what = str(tin.get("command") or tin.get("file_path") or tin.get("pattern") or "")[:200]
    role = os.environ.get("STRONG_ROLE", "")
    task = os.environ.get("STRONG_TASK_ID", "")
    try:
        gen = int(os.environ.get("STRONG_GEN", ""))
    except ValueError:
        gen = None
    now = int(time.time())
    ok, reason = False, "нет задачи STRONG"
    if role in ("arch", "exec") and TASK_RE.fullmatch(f"STRONG_TASK_ID={task}") and (role == "arch" or gen):
        try:
            with open(os.environ["STRONG_PUBKEY_FILE"], encoding="utf-8") as f:
                pub = f.read()
            with open(os.environ["STRONG_FLAG_FILE"], encoding="utf-8") as f:
                text = f.read()
        except Exception:
            ok, reason = False, "нет флага ядра или открытого ключа"
        else:
            st = load_state()
            ok, reason, seq, _ = check_flag_text(text, pub, os.environ.get("STRONG_REPO", ""), now,
                                                 int(st.get("max_seq", 0)), "*" if role == "arch" else task, gen)
            if seq is not None and (ok or reason in ("СТОП владельца", "задача или поколение запуска не разрешены")):
                st["max_seq"] = max(int(st.get("max_seq", 0)), seq)
                save_state(st)
    action_log({"ts": now, "role": role, "task": task, "gen": gen, "tool": tool, "what": what,
                "decision": "разрешено" if ok else "запрещено", "reason": reason})
    log(f"local {tool}: {reason}")
    if not ok:
        block(f"STRONG: действие запрещено ({reason}). Ничего не меняй. Заверши работу и сообщи: "
              f"«Остановлено флагом STRONG: {reason}».")
    sys.exit(0)


def _out_of_time(signum, frame):
    raise TimeoutError("хук не уложился во время")


def main() -> None:
    """Любой сбой самого хука — запрет (код 2). Код 1 и истёкшее время Claude Code запретом не считает."""
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if hasattr(signal, "SIGALRM"):
            signal.signal(signal.SIGALRM, _out_of_time)
            signal.alarm(BUDGET.get(mode, 20))
        {"pretool": mode_pretool, "claim": mode_claim, "session": mode_session, "local": mode_local}.get(
            mode, lambda: block("STRONG: неизвестный режим хука"))()
    except SystemExit:
        raise
    except BaseException as e:   # включая TimeoutError от будильника и KeyboardInterrupt
        block(f"STRONG: действие запрещено (сбой проверки флага: {type(e).__name__}). "
              "Ничего не меняй, не коммить и не пушь. Заверши работу и сообщи: "
              "«Остановлено флагом STRONG: сбой проверки».")


if __name__ == "__main__":
    main()
