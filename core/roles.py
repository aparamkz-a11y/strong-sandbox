"""Запуск ролей ЗАПУСК-1: архитекторы, исполнители, расшифровка голоса.

Ядро само модели не вызывает. Каждая работа — отдельный запуск юнита systemd своего слота
(свой пользователь Linux, своя cgroup, свои ограничения ЦП и памяти). Ядро:
  1) кладёт задание в /var/lib/strong/jobs/<слот>/ (папка ядра, роль только читает);
  2) включает юнит (systemctl start; право на это ядру даёт правило polkit, больше ни на что);
  3) ждёт ответ в /var/lib/strong/out/<слот>/<номер работы>.json (папка роли, ядро только читает).
«СТОП» — systemctl stop: systemd убивает всю cgroup юнита, включая фон, setsid, nohup и двойной fork.

Ядро никогда не запускает git и другие программы в папках ролей: роль могла подменить там
.git/config и выполнить свой код от имени ядра. Результат исполнителя ядро получает tar-архивом
и разбирает сам (gitops.compare).

В тестах вместо systemd — поддельный запускатель по HTTP (STRONG_RUNNER=http://…).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import requests

from . import settings as S

log = logging.getLogger("strong.roles")

EXEC_SLOTS = ["exec1", "exec2", "exec3"]
ARCH_SLOT = {"gpt": "arch-gpt", "claude": "arch-claude"}
VOICE_SLOT = "voice"
SCOUT_SLOT = "scout"                  # ДОСТРОЙКА-1: разведчик — поиск и чтение страниц (Codex, только подписка)
ALL_SLOTS = EXEC_SLOTS + list(ARCH_SLOT.values()) + [VOICE_SLOT, SCOUT_SLOT]
JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")


def unit(slot: str) -> str:
    if slot in EXEC_SLOTS:
        return f"strong-exec@{slot[-1]}.service"
    if slot in ALL_SLOTS:
        return f"strong-{slot}.service"
    raise ValueError(f"неизвестный слот {slot}")


class Runner:
    def start(self, slot: str, job: dict, files: dict[str, bytes]) -> None: ...
    def state(self, slot: str) -> str: ...                 # active | activating | inactive | failed | …
    def output(self, slot: str, job_id: str) -> tuple[dict | None, bytes | None]: ...
    def stop(self, slots: list[str]) -> None: ...


class SystemdRunner(Runner):
    def __init__(self, jobs: Path, out: Path):
        self.jobs, self.out = jobs, out

    @staticmethod
    def _systemctl(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=timeout)

    def start(self, slot: str, job: dict, files: dict[str, bytes]) -> None:
        d = self.jobs / slot
        for p in d.iterdir():                       # прошлое задание убрать
            if p.is_file() or p.is_symlink():
                p.unlink()
        for name, data in files.items():
            if "/" in name or name.startswith("."):
                raise ValueError("недопустимое имя файла задания")
            _write(d / name, data, 0o640)
        _write(d / "job.json", json.dumps(job, ensure_ascii=False).encode(), 0o640)   # последним
        r = self._systemctl("start", unit(slot), timeout=90)
        if r.returncode != 0:
            raise RuntimeError(f"юнит {unit(slot)} не запустился: {r.stderr.strip()[:200]}")

    def state(self, slot: str) -> str:
        r = self._systemctl("show", "-p", "ActiveState", "--value", unit(slot), timeout=30)
        return r.stdout.strip() or "unknown"

    def output(self, slot: str, job_id: str) -> tuple[dict | None, bytes | None]:
        if not JOB_ID_RE.fullmatch(job_id):
            return None, None
        p = self.out / slot / f"{job_id}.json"
        try:
            if p.is_symlink() or p.stat().st_size > 2_000_000:
                return None, None
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            return None, None
        if not isinstance(data, dict) or data.get("job_id") != job_id:
            return None, None
        tar = self.out / slot / f"{job_id}.tar"
        blob = None
        if tar.exists() and not tar.is_symlink() and tar.stat().st_size <= 60_000_000:
            blob = tar.read_bytes()
        return data, blob

    def stop(self, slots: list[str]) -> None:
        if slots:
            r = self._systemctl("stop", *[unit(s) for s in slots], timeout=60)
            if r.returncode != 0:
                log.error("остановка юнитов: %s", r.stderr.strip()[:300])


class HttpRunner(Runner):
    """Поддельный запускатель для тестов: те же действия по HTTP."""

    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def start(self, slot, job, files):
        import base64
        r = requests.post(f"{self.base}/start", timeout=30, json={
            "slot": slot, "job": job, "files": {k: base64.b64encode(v).decode() for k, v in files.items()}})
        r.raise_for_status()

    def state(self, slot):
        r = requests.get(f"{self.base}/state", params={"slot": slot}, timeout=30)
        r.raise_for_status()
        return r.json()["state"]

    def output(self, slot, job_id):
        import base64
        r = requests.get(f"{self.base}/output", params={"slot": slot, "job_id": job_id}, timeout=30)
        if r.status_code == 404:
            return None, None
        r.raise_for_status()
        d = r.json()
        return d["out"], (base64.b64decode(d["tar"]) if d.get("tar") else None)

    def stop(self, slots):
        requests.post(f"{self.base}/stop", json={"slots": slots}, timeout=30)


def _write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


_runner: Runner | None = None


def runner() -> Runner:
    global _runner
    if _runner is None:
        _runner = (HttpRunner(S.RUNNER) if S.RUNNER.startswith("http")
                   else SystemdRunner(S.JOBS_DIR, S.OUT_DIR))
    return _runner


def stop_all() -> None:
    """«СТОП» для всех ролей: юниты исполнителей, архитекторов и голоса гасятся вместе с cgroup."""
    try:
        runner().stop(ALL_SLOTS)
    except Exception as e:      # не роняем обработку «СТОП»: режим уже записан в базе
        log.error("остановка ролей: %s", type(e).__name__)


def stop_all_async() -> threading.Thread:
    t = threading.Thread(target=stop_all, daemon=True, name="strong-stop-roles")
    t.start()
    return t


def results_dir() -> Path:
    d = S.STATE / "results"
    d.mkdir(parents=True, exist_ok=True)
    return d


def keep_result(job_id: str, blob: bytes) -> Path:
    """Архив исполнителя копируется в папку ядра сразу: слот может занять следующая работа."""
    p = results_dir() / f"{job_id}.tar"
    _write(p, blob, 0o600)
    return p


def drop_results(prefix: str) -> None:
    for p in results_dir().glob(f"{prefix}*"):
        if p.is_file():
            p.unlink()
    shutil.rmtree(results_dir() / "tmp", ignore_errors=True)
