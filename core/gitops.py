"""Git и GitHub на стороне ядра (ЗАПУСК-1).

Всё — только в собственной копии репозитория ядра (S.CORE_REPO_DIR). Ключ GitHub — только у ядра,
в заголовке через окружение git (не в аргументах команд).

Исполнитель получает tar с деревом базовой версии и возвращает tar своей рабочей копии. Ядро:
- разбирает архив само, без git и без распаковки на диск (символьные ссылки, «..», устройства,
  слишком большие файлы — отказ);
- сравнивает с базой; служебный мусор (__pycache__, .pytest_cache, *.pyc) не считается изменением;
- пропускает только разрешённые пути; запрещённые — отказ всей отправки;
- коммитит и отправляет ветку claude/strong-launch-<номер>, создаёт PR.
"""
from __future__ import annotations

import base64
import io
import os
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

from . import repos as R
from . import settings as S

JUNK_PARTS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".ruff_cache"}
MAX_FILE = 1_000_000
MAX_TOTAL = 20_000_000
MAX_FILES = 3000
AUTHOR = {"GIT_AUTHOR_NAME": "strong-core", "GIT_AUTHOR_EMAIL": "strong@invalid",
          "GIT_COMMITTER_NAME": "strong-core", "GIT_COMMITTER_EMAIL": "strong@invalid"}


class GitError(RuntimeError):
    pass


def install_git_auth(token: str, remote: str) -> None:
    """Ключ для git push ядра — заголовком через переменные окружения git (не в адресе и не
    в аргументах). Только для адреса этого хранилища (PR (2): у каждого хранилища свой ключ — ключ
    песочницы не уходит в другие хранилища). Добавляется к уже заданным GIT_CONFIG_*."""
    if not token or not remote.startswith("https://github.com/"):
        return
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    os.environ[f"GIT_CONFIG_KEY_{n}"] = f"http.{remote}.extraheader"
    os.environ[f"GIT_CONFIG_VALUE_{n}"] = f"AUTHORIZATION: basic {basic}"
    os.environ["GIT_CONFIG_COUNT"] = str(n + 1)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"


def git(*args: str, repo: Path | None = None, input: bytes | None = None, timeout: int = 120,
        env: dict | None = None) -> bytes:
    cmd = ["git"] + (["-C", str(repo)] if repo else []) + list(args)
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout,
                       env=dict(os.environ, **(env or {})))
    if r.returncode != 0:
        raise GitError(f"git {args[0]}: {_head_tail(r.stderr.decode(errors='replace').strip())}")
    return r.stdout


def _head_tail(text: str, head: int = 150, tail: int = 600) -> str:
    """Начало и конец вывода git: причину отказа (например «! [remote rejected] …») git пишет в конце."""
    return text if len(text) <= head + tail else f"{text[:head]} … {text[-tail:]}"


def _r(r: "R.Repo | None") -> "R.Repo":
    """Хранилище вызова: не указано — песочница (как до PR (2))."""
    return r or R.default()


def _env(r: "R.Repo", env: dict | None = None) -> dict:
    return dict(r.git_env(), **(env or {}))


def repo(r: "R.Repo | None" = None) -> Path:
    r = _r(r)
    d = r.dir
    if not (d / ".git").exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--no-tags", "--no-checkout", r.remote, str(d), timeout=300, env=_env(r))
    return d


def fetch(r: "R.Repo | None" = None) -> None:
    r = _r(r)
    git("fetch", "-q", "--prune", "--no-tags", "origin",
        "+refs/heads/main:refs/remotes/origin/main",
        f"+refs/heads/{BRANCH_PREFIX}T-*:refs/remotes/origin/{BRANCH_PREFIX}T-*",
        f"+refs/heads/{S.STAGE_PREFIX}*:refs/remotes/origin/{S.STAGE_PREFIX}*",
        # ветка import (копия CRM) — у хранилищ проектов; шаблон, а не имя: ветки может ещё не быть
        *([] if r.default else [f"+refs/heads/{IMPORT_BRANCH}*:refs/remotes/origin/{IMPORT_BRANCH}*"]),
        repo=repo(r), timeout=300, env=_env(r))


# Ветки задач ЗАПУСК-1 — в своём пространстве имён: номера задач в базе запуска начинаются с T-0001
# и совпали бы со старыми ветками этапа А (claude/strong-T-0001 с открытым PR #4 уже есть на GitHub).
BRANCH_PREFIX = "claude/strong-launch-"
IMPORT_BRANCH = "import"            # копия CRM (этап 0 проекта) — ветка import закрытого хранилища


def branch_name(task_id: str) -> str:
    return f"{BRANCH_PREFIX}{task_id}"


def remote_sha(branch: str, r: "R.Repo | None" = None) -> str | None:
    r = _r(r)
    out = git("ls-remote", "origin", f"refs/heads/{branch}", repo=repo(r), timeout=60, env=_env(r)).decode().split()
    return out[0] if out else None


def rev(ref: str, r: "R.Repo | None" = None) -> str:
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", repo=repo(r)).decode().strip()


def archive(sha: str, r: "R.Repo | None" = None) -> bytes:
    return git("archive", "--format=tar", sha, repo=repo(r), timeout=120)


# ---------------------------------------------------------------- разбор архивов и сравнение
@dataclass
class Tree:
    files: dict[str, tuple[bytes, bool]] = field(default_factory=dict)   # путь → (содержимое, исполняемый)
    problems: list[str] = field(default_factory=list)


def _junk(path: str) -> bool:
    parts = path.split("/")
    return any(p in JUNK_PARTS for p in parts) or path.endswith((".pyc", ".pyo"))


def read_tar(blob: bytes, max_file: int = MAX_FILE, max_total: int = MAX_TOTAL) -> Tree:
    """Дерево файлов из tar без распаковки на диск. Потолки по умолчанию — для кода; «работа» передаёт свои."""
    t = Tree()
    total = 0
    try:
        tf = tarfile.open(fileobj=io.BytesIO(blob), mode="r:")
    except tarfile.TarError:
        t.problems.append("архив повреждён")
        return t
    with tf:
        for m in tf:
            name = m.name
            while name.startswith("./"):
                name = name[2:]
            if not name or name == "." or m.isdir():
                continue
            if name.startswith("/") or ".." in name.split("/") or "\\" in name or "\0" in name:
                t.problems.append("недопустимый путь в архиве")
                continue
            if _junk(name):
                continue
            if m.issym() or m.islnk():
                t.problems.append(f"символьная ссылка: {name}")
                continue
            if not m.isfile():
                t.problems.append(f"не обычный файл: {name}")
                continue
            if m.size > max_file:
                t.problems.append(f"слишком большой файл: {name}")
                continue
            total += m.size
            if total > max_total or len(t.files) >= MAX_FILES:
                t.problems.append("слишком много данных")
                break
            f = tf.extractfile(m)
            t.files[name] = (f.read() if f else b"", bool(m.mode & 0o111))
    return t


def path_allowed(path: str, extra: list[str]) -> str | None:
    """None — можно; иначе причина отказа."""
    if any(part.startswith(".git") for part in path.split("/")):
        return "служебный файл git"
    if any(path == p.rstrip("/") or path.startswith(p) for p in S.FORBIDDEN):
        return "запрещённая папка"
    if any(path.startswith(p) for p in S.DEFAULT_ALLOWED):
        return None
    for e in extra:
        if (e.endswith("/") and path.startswith(e)) or path == e:
            return None
    return "путь не разрешён в одобренной карточке"


def extra_paths(files: list[str]) -> tuple[list[str], list[str]]:
    """Из плана — дополнительные разрешённые пути. Возвращает (разрешённые, отклонённые)."""
    ok, bad = [], []
    for f in files:
        p = f.strip()
        while p.startswith("./"):
            p = p[2:]
        if not p or p.startswith("/") or ".." in p.split("/") or "*" in p or "\\" in p:
            bad.append(f)
            continue
        if any(p.startswith(d) for d in S.DEFAULT_ALLOWED):
            continue
        why = path_allowed(p, [p])
        if why:
            bad.append(f)
        else:
            ok.append(p)
    return sorted(set(ok)), bad


@dataclass
class Changes:
    changed: dict[str, tuple[bytes, bool]] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)     # «путь — причина»
    problems: list[str] = field(default_factory=list)

    @property
    def paths(self) -> list[str]:
        return sorted(list(self.changed) + self.deleted)


def compare(base: Tree, result: Tree, extra: list[str]) -> Changes:
    ch = Changes(problems=list(result.problems))
    for path, (data, x) in result.files.items():
        old = base.files.get(path)
        if old == (data, x):
            continue
        why = path_allowed(path, extra)
        if why:
            ch.refused.append(f"{path} — {why}")
        else:
            ch.changed[path] = (data, x)
    for path in base.files:
        if path not in result.files:
            why = path_allowed(path, extra)
            if why:
                ch.refused.append(f"{path} (удалён) — {why}")
            else:
                ch.deleted.append(path)
    return ch


# ---------------------------------------------------------------- коммит, push, PR
PUSH_RETRY_SEC = 10                 # пауза перед проверкой ветки после неудачного push


def commit_and_push(task_id: str, base_sha: str, ch: Changes, message: str, when: int,
                    expect_remote: str | None, may_retry=None, r: "R.Repo | None" = None) -> str:
    """Коммит поверх base_sha и push в claude/strong-launch-<номер>. Дата коммита фиксирована (when):
    повтор шага после сбоя ядра даёт тот же коммит, и push ничего не меняет.
    expect_remote — какой должна быть ветка на GitHub до push (None — ветки быть не должно).
    После неудачного push: пауза, и если ветка уже указывает на наш коммит — успех; иначе ещё одна
    попытка, если may_retry() разрешает (например, нет «СТОП»)."""
    r = _r(r)
    writable(r)
    d = repo(r)
    idx = S.STATE / ("core-index" if r.default else f"core-index-{r.short}")
    env = dict(AUTHOR, GIT_INDEX_FILE=str(idx), GIT_AUTHOR_DATE=f"{when} +0500",
               GIT_COMMITTER_DATE=f"{when} +0500")
    git("read-tree", base_sha, repo=d, env=env)
    for path, (data, x) in sorted(ch.changed.items()):
        blob = git("hash-object", "-w", "--stdin", repo=d, input=data, env=env).decode().strip()
        git("update-index", "--add", "--cacheinfo", f"{'100755' if x else '100644'},{blob},{path}", repo=d, env=env)
    for path in ch.deleted:
        git("update-index", "--force-remove", path, repo=d, env=env)
    tree = git("write-tree", repo=d, env=env).decode().strip()
    commit = git("commit-tree", tree, "-p", base_sha, "-m", message, repo=d, env=env).decode().strip()
    idx.unlink(missing_ok=True)
    branch = branch_name(task_id)
    current = remote_sha(branch, r)
    if current == commit:
        return commit                                   # повтор после сбоя: уже отправлено
    if current != expect_remote:
        raise GitError(f"ветка {branch} на GitHub изменилась без ядра")
    lease = f"--force-with-lease=refs/heads/{branch}:{expect_remote or ''}"
    try:
        git("push", "-q", lease, "origin", f"{commit}:refs/heads/{branch}", repo=d, timeout=180, env=_env(r))
    except GitError:
        time.sleep(PUSH_RETRY_SEC)
        try:
            if remote_sha(branch, r) == commit:
                return commit                           # GitHub принял, но ответ потерялся
        except GitError:
            pass
        if may_retry is not None and not may_retry():
            raise
        git("push", "-q", lease, "origin", f"{commit}:refs/heads/{branch}", repo=d, timeout=180, env=_env(r))
    return commit


def writable(r: "R.Repo") -> None:
    """В хранилище «только чтение» (CRM) ядро не пишет никогда — проверка кодом перед каждой записью."""
    if r.read_only:
        raise GitError(f"хранилище {r.name} — только чтение: запись запрещена")


# ---------------------------------------------------------------- ветки этапов проекта
def stage_branch(pid: str, no: int) -> str:
    return f"{S.STAGE_PREFIX}{pid.lower()}-{no}"


def _stage_ref(branch: str) -> str:
    """Ядро пишет в ветку этапа только так: имя stage/…, никогда main. Проверка кодом перед каждым push."""
    if not branch.startswith(S.STAGE_PREFIX) or branch in ("main", "master") or ".." in branch:
        raise GitError(f"запись в ветку {branch} ядру не разрешена")
    return f"refs/heads/{branch}"


class Halted(Exception):
    """«СТОП» (общий или проекта) — запись в GitHub не делается."""


def stage_create(branch: str, base_sha: str, may_push=lambda: True, r: "R.Repo | None" = None) -> str:
    """Ветка этапа от base_sha (main или ветка прошлого этапа). Уже есть — не трогаем (история не переписывается).
    may_push() проверяется непосредственно перед push: False — Halted, в GitHub ничего не пишется."""
    ref = _stage_ref(branch)
    r = _r(r)
    writable(r)
    current = remote_sha(branch, r)
    if current:
        return current
    if not may_push():
        raise Halted(branch)
    git("push", "-q", f"--force-with-lease={ref}:", "origin", f"{base_sha}:{ref}", repo=repo(r), timeout=180,
        env=_env(r))
    return base_sha


def stage_merge(branch: str, expect_head: str, task_sha: str, message: str, when: int,
                may_push=lambda: True, r: "R.Repo | None" = None) -> tuple[str, str]:
    """Принятая задача — в ветку этапа: слияние без рабочей копии (merge-tree), коммит с двумя родителями,
    push только поверх ожидаемой вершины (без перезаписи истории). («ok», sha) | («conflict», файлы) |
    («moved», вершина) — ветку этапа кто-то сдвинул; («stopped», "») — «СТОП» перед push, ничего не записано."""
    ref = _stage_ref(branch)
    rp = _r(r)
    writable(rp)
    d = repo(rp)
    current = remote_sha(branch, rp)
    if current != expect_head:
        if current:
            # повтор шага после перезапуска ядра: этот же шаг уже влил задачу (родители — прежняя вершина и
            # коммит задачи) — тот же итог, а не «ветку сдвинули»
            fetch(rp)
            try:
                parents = git("rev-list", "--parents", "-n", "1", current, repo=d).decode().split()[1:]
            except GitError:
                parents = []
            if parents == [expect_head, task_sha]:
                return "ok", current
        return "moved", current or ""
    fetch(rp)
    if subprocess.run(["git", "-C", str(d), "merge-base", "--is-ancestor", task_sha, expect_head],
                      capture_output=True, timeout=60, env=dict(os.environ)).returncode == 0:
        return "ok", expect_head          # повтор после перезапуска: задача уже в ветке этапа — второго слияния нет
    r = subprocess.run(["git", "-C", str(d), "merge-tree", "--write-tree", "--no-messages", "--name-only",
                        expect_head, task_sha], capture_output=True, timeout=120, env=dict(os.environ))
    lines = r.stdout.decode(errors="replace").split("\n")
    if r.returncode == 1:
        return "conflict", ", ".join(x for x in lines[1:] if x.strip())[:500]
    if r.returncode != 0:
        raise GitError(f"git merge-tree: {_head_tail(r.stderr.decode(errors='replace'))}")
    tree = lines[0].strip()
    env = dict(AUTHOR, GIT_AUTHOR_DATE=f"{when} +0500", GIT_COMMITTER_DATE=f"{when} +0500")
    commit = git("commit-tree", tree, "-p", expect_head, "-p", task_sha, "-m", message, repo=d, env=env).decode().strip()
    if not may_push():
        return "stopped", ""
    git("push", "-q", f"--force-with-lease={ref}:{expect_head}", "origin", f"{commit}:{ref}", repo=d, timeout=180,
        env=_env(rp))
    return "ok", commit


def diff_text(base_sha: str, head_sha: str, limit: int = 60_000, r: "R.Repo | None" = None) -> str:
    out = git("diff", "--no-color", "--no-ext-diff", base_sha, head_sha, repo=repo(r)).decode(errors="replace")
    return out if len(out) <= limit else out[:limit] + "\n…[дифф обрезан]"


class GitHub:
    def __init__(self, token: str, repo_name: str, api: str):
        self.repo, self.api = repo_name, api
        self.h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                  "X-GitHub-Api-Version": "2022-11-28"}

    def find_pr(self, head: str, base: str) -> str | None:
        owner = self.repo.split("/")[0]
        r = requests.get(f"{self.api}/repos/{self.repo}/pulls", headers=self.h, timeout=30,
                         params={"head": f"{owner}:{head}", "base": base, "state": "all"})
        r.raise_for_status()
        prs = r.json()
        return prs[0]["html_url"] if prs else None

    def create_pr(self, head: str, base: str, title: str, body: str) -> str:
        existing = self.find_pr(head, base)
        if existing:
            return existing
        r = requests.post(f"{self.api}/repos/{self.repo}/pulls", headers=self.h, timeout=30,
                          json={"head": head, "base": base, "title": title, "body": body})
        r.raise_for_status()
        return r.json()["html_url"]

    def info(self) -> dict:
        """Сведения о хранилище по API (default_branch, private) или {} — нет доступа или GitHub не ответил."""
        try:
            r = requests.get(f"{self.api}/repos/{self.repo}", headers=self.h, timeout=30)
            data = r.json() if r.status_code == 200 else {}
            return data if isinstance(data, dict) else {}
        except (requests.RequestException, ValueError):
            return {}

    def visibility(self) -> str:
        """private | public | unknown — вид хранилища по API (сверяется с мандатом перед каждой отправкой)."""
        try:
            r = requests.get(f"{self.api}/repos/{self.repo}", headers=self.h, timeout=30)
            if r.status_code != 200:
                return "unknown"
            v = r.json().get("private")
            return "private" if v is True else "public" if v is False else "unknown"
        except (requests.RequestException, ValueError):
            return "unknown"

    def checks(self, sha: str) -> str:
        """pending | success | failure | none. Сначала с ключом ядра; если у ключа нет права
        на проверки (403/404) — без ключа: репозиторий публичный."""
        url = f"{self.api}/repos/{self.repo}/commits/{sha}/check-runs"
        r = requests.get(url, headers=self.h, timeout=30)
        if r.status_code in (403, 404):
            r = requests.get(url, headers={k: v for k, v in self.h.items() if k != "Authorization"}, timeout=30)
        if r.status_code != 200:
            return "none"
        runs = r.json().get("check_runs", [])
        if not runs:
            return "none"
        if any(x.get("status") != "completed" for x in runs):
            return "pending"
        ok = all(x.get("conclusion") in ("success", "skipped", "neutral") for x in runs)
        return "success" if ok else "failure"


def github(r: "R.Repo | None" = None) -> GitHub:
    """API GitHub с ключом этого хранилища (у песочницы — прежний ключ ядра)."""
    r = _r(r)
    return GitHub(r.token(), r.name, S.GITHUB_API)


def is_ancestor(a: str, b: str, r: "R.Repo | None" = None) -> bool:
    return subprocess.run(["git", "-C", str(repo(r)), "merge-base", "--is-ancestor", a, b], capture_output=True,
                          timeout=60, env=dict(os.environ)).returncode == 0


def wait_until(deadline: float) -> bool:
    return time.time() < deadline
