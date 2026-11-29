"""Публикация подписанного флага «СТОП/ИДИ» в ветку strong-flag.

Каждая публикация — один коммит без родителей с файлом flag.txt, отправляется принудительно
(история ветки не нужна). Нет ядра — нет свежего «ИДИ» — через GO_TTL секунд все исполнители
блокируются хуком сами.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from . import flag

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


def publish(repo_dir: Path, remote: str, private_pem: bytes, state: str, seq: int, repo: str,
            tasks: dict | None = None, now: int | None = None) -> str:
    ensure_repo(repo_dir, remote)
    text = flag.sign(private_pem, state, seq, repo, tasks=tasks, now=now)
    blob = _git(repo_dir, "hash-object", "-w", "--stdin", stdin=text)
    tree = _git(repo_dir, "mktree", stdin=f"100644 blob {blob}\tflag.txt\n")
    commit = _git(repo_dir, "commit-tree", tree, "-m", f"flag {state} seq {seq}")
    _git(repo_dir, "push", "-q", "-f", "origin", f"{commit}:refs/heads/strong-flag")
    return text
