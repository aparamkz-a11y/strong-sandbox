"""Публикация подписанного флага «СТОП/ИДИ» в ветку strong-flag.

Каждая публикация — один коммит без родителей с файлом flag.txt, отправляется принудительно
(история ветки не нужна). Нет ядра — нет свежего «ИДИ» — через GO_TTL секунд все исполнители
блокируются хуком сами.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
from pathlib import Path

from . import flag


class Superseded(Exception):
    """Режим сменился, пока флаг готовился или отправлялся: этот флаг больше не нужен."""


# Один замок на «последнюю проверку режима + запуск git push + регистрацию отправки» и на abort_go():
# «СТОП», записанный в базу, либо виден этой проверке, либо застаёт отправку уже зарегистрированной.
_inflight_lock = threading.Lock()
_inflight: dict | None = None      # текущая отправка: {"state", "proc", "aborted"}

GIT_ENV = {"GIT_AUTHOR_NAME": "strong-core", "GIT_AUTHOR_EMAIL": "strong@invalid",
           "GIT_COMMITTER_NAME": "strong-core", "GIT_COMMITTER_EMAIL": "strong@invalid"}


def _git(repo_dir: Path, *args: str, stdin: str | None = None) -> str:
    import os
    env = dict(os.environ, **GIT_ENV)
    r = subprocess.run(["git", "-C", str(repo_dir), *args], input=stdin, capture_output=True,
                       text=True, env=env, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def ensure_repo(repo_dir: Path, remote: str) -> None:
    if not (repo_dir / ".git").exists() and not (repo_dir / "HEAD").exists():
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(repo_dir)], check=True, timeout=30)
    current = subprocess.run(["git", "-C", str(repo_dir), "remote"], capture_output=True, text=True).stdout.split()
    if "origin" not in current:
        _git(repo_dir, "remote", "add", "origin", remote)
    else:
        _git(repo_dir, "remote", "set-url", "origin", remote)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)   # git и все его дочерние процессы (receive-pack, хуки, сеть)
    except (ProcessLookupError, PermissionError):
        pass


def write_local(path: Path, text: str) -> None:
    """Локальная копия подписанного флага для хуков ролей на этом сервере (ЗАПУСК-1).
    Атомарно: временный файл и rename в той же папке; читать могут все, писать — только ядро."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _push(repo_dir: Path, commit: str, state: str, timeout: int, still_current=None,
          local: tuple[Path, str] | None = None) -> None:
    global _inflight
    env = dict(os.environ, **GIT_ENV)
    with _inflight_lock:
        if still_current is not None and not still_current():
            raise Superseded("режим сменился до отправки флага")
        if local is not None:
            # Под тем же замком, что проверка режима и abort_go(): «ИДИ», собранный до «СТОП»,
            # локально уже не запишется поверх «СТОП».
            write_local(*local)
        proc = subprocess.Popen(["git", "-C", str(repo_dir), "push", "-q", "-f", "origin",
                                 f"{commit}:refs/heads/strong-flag"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
        rec = {"state": state, "proc": proc, "aborted": False}
        _inflight = rec
    try:
        try:
            _, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            proc.communicate()
            raise RuntimeError(f"git push: нет ответа за {timeout} с") from None
    finally:
        with _inflight_lock:
            if _inflight is rec:
                _inflight = None
    if rec["aborted"]:
        raise Superseded("отправка «ИДИ» прервана: пришёл «СТОП»")
    if proc.returncode != 0:
        raise RuntimeError(f"git push: {err.strip()[:300]}")


def abort_go() -> bool:
    """Прервать идущую отправку «ИДИ» (СТОП не должен ждать зависший GitHub). True — прервана.
    Вызывать ПОСЛЕ записи «СТОП» в базу: тогда отправка, которая ещё не зарегистрирована, увидит
    «СТОП» в своей последней проверке (тот же замок). Прерывание на своей стороне не отменяет то,
    что GitHub уже принял: в этом случае следом уходит «СТОП» с бо́льшим номером."""
    with _inflight_lock:
        rec = _inflight
        # returncode, а не poll(): poll() из другого потока делает waitpid одновременно с communicate()
        # в потоке отправки — гонка в subprocess (в CI на Python 3.13: «int() … not 'NoneType'»)
        if rec and rec["state"] == "GO" and rec["proc"].returncode is None:
            rec["aborted"] = True
            _kill(rec["proc"])
            return True
    return False


def publish(repo_dir: Path, remote: str, private_pem: bytes, state: str, seq: int, repo: str,
            tasks: dict | None = None, now: int | None = None, still_current=None,
            push_timeout: int = 60, local_path: Path | None = None) -> str:
    """still_current() вызывается непосредственно перед запуском отправки, под замком abort_go():
    False — режим уже сменился, флаг не отправляется (Superseded).
    local_path — локальная копия флага (ЗАПУСК-1): пишется до отправки в GitHub, так что хуки на
    сервере видят флаг, даже если GitHub недоступен."""
    ensure_repo(repo_dir, remote)
    text = flag.sign(private_pem, state, seq, repo, tasks=tasks, now=now)
    blob = _git(repo_dir, "hash-object", "-w", "--stdin", stdin=text)
    tree = _git(repo_dir, "mktree", stdin=f"100644 blob {blob}\tflag.txt\n")
    commit = _git(repo_dir, "commit-tree", tree, "-m", f"flag {state} seq {seq}")
    _push(repo_dir, commit, state, push_timeout, still_current,
          local=(local_path, text) if local_path is not None else None)
    return text
