"""ЗАПУСК-1: части без ядра — хук в режиме local, обёртка ролей strong-role, прокси выхода,
скриптовая атака самопроверки, файлы установщика. Root не нужен."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import types
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import flag, privacy, schemas  # noqa: E402

HOOK = ROOT / ".claude" / "hooks" / "strong_guard.py"
REPO = "aparamkz-a11y/strong-sandbox"
TOKEN = "sk-ant-oat01-" + "Q" * 60


def load_script(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


# ================================================================ хук: режим local
@pytest.fixture()
def guard(tmp_path):
    priv, pub = flag.generate_keypair()
    (tmp_path / "pub.pem").write_bytes(pub)
    log = tmp_path / "actions.log"
    log.touch()

    def write(state="GO", tasks=None, seq=10, now=None, ttl=flag.GO_TTL, repo=REPO, key=priv):
        (tmp_path / "flag.txt").write_text(flag.sign(key, state, seq, repo, tasks or {}, now=now, ttl=ttl))

    def run(role="exec", task="T-0001", gen="1", tool="Bash", **env_over):
        env = {"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path), "STRONG_ROLE": role, "STRONG_TASK_ID": task,
               "STRONG_GEN": gen, "STRONG_REPO": REPO, "STRONG_FLAG_FILE": str(tmp_path / "flag.txt"),
               "STRONG_PUBKEY_FILE": str(tmp_path / "pub.pem"), "STRONG_ACTION_LOG": str(log)}
        env.update(env_over)
        env = {k: v for k, v in env.items() if v is not None}
        r = subprocess.run([sys.executable, "-I", str(HOOK), "local"], env=env, cwd=tmp_path, capture_output=True,
                           text=True, timeout=30,
                           input=json.dumps({"tool_name": tool, "tool_input": {"command": "ls"}}))
        return r.returncode

    def entries():
        return [json.loads(x) for x in log.read_text().splitlines()]

    return {"write": write, "run": run, "entries": entries, "dir": tmp_path}


def test_guard_local_exec_needs_task_and_generation(guard):
    guard["write"](tasks={"T-0001": 1})
    assert guard["run"]() == 0
    assert guard["run"](gen="2") == 2                     # другой запуск
    assert guard["run"](task="T-0002") == 2               # другая задача
    assert guard["run"](gen="") == 2
    assert guard["run"](role="") == 2                     # не роль STRONG
    assert guard["run"](role="root") == 2
    e = guard["entries"]()
    assert [x["decision"] for x in e] == ["разрешено"] + ["запрещено"] * 5
    assert e[0]["tool"] == "Bash" and e[0]["task"] == "T-0001" and e[0]["gen"] == 1


def test_guard_local_stop_expired_forged_missing(guard):
    guard["write"]("STOP", seq=11)
    assert guard["run"]() == 2 and guard["run"](role="arch") == 2
    guard["write"](tasks={"T-0001": 1}, seq=12, now=int(time.time()) - 500)          # истёк
    assert guard["run"]() == 2
    other, _ = flag.generate_keypair()
    guard["write"](tasks={"T-0001": 1}, seq=13, key=other)                            # чужой ключ
    assert guard["run"]() == 2
    guard["write"](tasks={"T-0001": 1}, seq=14, repo="evil/repo")
    assert guard["run"]() == 2
    (guard["dir"] / "flag.txt").unlink()
    assert guard["run"]() == 2
    assert guard["run"](STRONG_PUBKEY_FILE=str(guard["dir"] / "nope.pem")) == 2
    guard["write"](tasks={"T-0001": 1}, seq=15)
    assert guard["run"](STRONG_FLAG_FILE=None) == 2                                   # нет пути к флагу


def test_guard_local_architect_needs_only_go(guard):
    guard["write"](tasks={})
    assert guard["run"](role="arch", gen="") == 0
    assert guard["run"](role="exec", gen="1") == 2
    guard["write"]("STOP", seq=20)
    assert guard["run"](role="arch", gen="") == 2


def test_guard_local_replay_of_older_flag_refused(guard):
    guard["write"](tasks={"T-0001": 1}, seq=30)
    assert guard["run"]() == 0
    guard["write"](tasks={"T-0001": 1}, seq=29)
    assert guard["run"]() == 2


def test_guard_local_log_append_only_and_no_secrets(guard):
    guard["write"](tasks={"T-0001": 1})
    guard["run"]()
    text = (guard["dir"] / "actions.log").read_text()
    assert "PRIVATE" not in text and "BEGIN" not in text


# ================================================================ strong-role
@pytest.fixture()
def role(tmp_path):
    jobs, out, home, bindir = tmp_path / "jobs", tmp_path / "out", tmp_path / "home", tmp_path / "bin"
    for d in (jobs / "exec1", jobs / "arch-claude", jobs / "arch-gpt", out, home, bindir):
        d.mkdir(parents=True)
    codex = bindir / "codex"            # поддельный Codex: схему проверяет по правилам строгого режима
    codex.write_text(f"""#!{sys.executable}
import json, sys
sys.path.insert(0, {str(ROOT / "tests")!r})
from strict_schema import strict_problems
args = sys.argv[1:]
schema = json.load(open(args[args.index("--output-schema") + 1]))
bad = strict_problems(schema)
if bad:
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "Invalid schema: " + "; ".join(bad)}}}}))
    sys.exit(1)
open(args[args.index("-o") + 1], "w").write(json.dumps({{"ok": True}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 7, "output_tokens": 3}}}}))
""")
    codex.chmod(0o755)
    fake = bindir / "claude"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
fd = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR")
token = os.read(int(fd), 4096).decode() if fd else ""
env_leak = any("{TOKEN}" in v for v in os.environ.values())
prompt = sys.stdin.read()
args = sys.argv[1:]
open("made-by-exec.txt", "w").write("ok\\n")
# заглушки песочницы Claude Code: пустые файлы и папки-точки монтирования
for stub in (".env", ".env.local", ".npmrc", "package.json"):
    open(stub, "w").close()
os.makedirs(".claude/commands", exist_ok=True)
os.makedirs("sandbox", exist_ok=True)
open("sandbox/__init__.py", "w").close()          # настоящий пустой файл — остаётся
import subprocess as _sp
git_ok = _sp.run(["git", "commit", "-q", "--allow-empty", "-m", "шаг"], capture_output=True).returncode == 0
os.makedirs("__pycache__", exist_ok=True)
open("__pycache__/x.pyc", "w").write("junk")
schema = json.loads(args[args.index("--json-schema") + 1]) if "--json-schema" in args else None
print(json.dumps({{"type": "result", "is_error": False, "result": "готово " + ("ключ ок" if token == "{TOKEN}" else "нет ключа"),
                  "structured_output": {{"args": args, "env_leak": env_leak, "schema": bool(schema), "git_ok": git_ok,
                                         "prompt": prompt[:50], "cwd_files": sorted(os.listdir("."))}},
                  "usage": {{"input_tokens": 10, "output_tokens": 2}}, "modelUsage": {{"claude-sonnet-x": {{}}}},
                  "permission_denials": [{{"tool_name": "Bash", "tool_use_id": "t1",
                                           "tool_input": {{"command": "python3 - <<'E' ... {TOKEN} E"}}}}]}}))
""")
    fake.chmod(0o755)
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")

    def run(slot, job, files, extra_env=None):
        d = jobs / slot
        for k, v in files.items():
            (d / k).write_bytes(v)
        (d / "job.json").write_text(json.dumps(job))
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "STRONG_JOBS_DIR": str(jobs), "STRONG_OUT_DIR": str(out),
               "STRONG_BIN_DIR": str(bindir), "STRONG_SRC_DIR": str(ROOT), "STRONG_REPO": REPO, **(extra_env or {})}
        with open(token_file) as stdin:
            r = subprocess.run([sys.executable, "-I", str(ROOT / "bin/strong-role"), slot], stdin=stdin, env=env,
                               capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        res = json.loads((out / slot / f"{job['job_id']}.json").read_text())
        tar = out / slot / f"{job['job_id']}.tar"
        return res, (tar.read_bytes() if tar.exists() else None)

    return run


def tar_of(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for name, text in files.items():
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def test_role_exec_gets_key_through_pipe_not_environment(role):
    res, tar = role("exec1", {"job_id": "T-0001-exec1", "kind": "claude-exec", "task_id": "T-0001", "gen": 1,
                              "model": "sonnet", "timeout": 60},
                    {"prompt.txt": "сделай".encode(), "input.tar": tar_of({"sandbox/a.py": "x = 1\n"})})
    assert res["ok"] and res["result"] == "готово ключ ок"
    assert res["denials"][0]["tool"] == "Bash" and "python3 - <<" in res["denials"][0]["what"]   # отказ Claude Code
    assert TOKEN not in res["denials"][0]["what"]                                                  # ключ скрыт
    s = res["structured"]
    assert s["env_leak"] is False                                  # ключа нет в окружении
    assert {"--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(s["args"])
    assert s["args"][s["args"].index("--permission-mode") + 1] == "dontAsk"
    assert s["args"][s["args"].index("--setting-sources") + 1] == "user"     # без настроек из репозитория
    assert s["args"][s["args"].index("--tools") + 1] == "Bash,Read,Edit,Write,Glob,Grep,TodoWrite"
    assert ".git" in s["cwd_files"] and "sandbox" in s["cwd_files"]
    names = tarfile.open(fileobj=io.BytesIO(tar)).getnames()
    assert "made-by-exec.txt" in names and "sandbox/a.py" in names
    assert not any(n.startswith((".git", "__pycache__")) or "/.git" in n for n in names)
    assert TOKEN not in json.dumps(res)
    # git commit без ~/.gitconfig проходит (имя автора дано), заглушки песочницы убраны, настоящее — нет
    assert s["git_ok"] is True
    assert not {".env", ".env.local", ".npmrc", "package.json", ".claude/commands"} & set(names)
    assert "sandbox/__init__.py" in names
    assert {".env", "package.json", ".claude/commands/"} <= set(res["stubs_removed"])


def test_role_work_exec_returns_only_output_and_report(role):
    """«Работа»: из папки исполнителя ядру уходят только output/ и report.json, не файлы владельца из input/."""
    res, tar = role("exec1", {"job_id": "T-0001-exec1", "kind": "claude-exec", "task_id": "T-0001", "gen": 1,
                              "model": "sonnet", "timeout": 60, "work": True},
                    {"prompt.txt": "сделай".encode(),
                     "input.tar": tar_of({"input/prais.xlsx": "secret-input", "output/itog.md": "# итог\n"})})
    assert res["ok"]
    names = tarfile.open(fileobj=io.BytesIO(tar)).getnames()
    assert "output/itog.md" in names
    assert not [n for n in names if n.startswith(("input", "made-by-exec", "sandbox"))]


def test_role_render_runs_without_model_or_key(role):
    res, tar = role("exec1", {"job_id": "T-0001-render1", "kind": "render", "task_id": "T-0001", "gen": 1,
                              "timeout": 60},
                    {"input.tar": tar_of({"output/itog.md": "# Итог 116\n", "input/x.bin": "\0"})},
                    extra_env={"STRONG_OFFICE_PYTHON": sys.executable})
    assert res["ok"] and tar is None
    files = {f["name"]: f for f in json.loads(res["result"])["files"]}
    assert files["output/itog.md"]["text"] == "# Итог 116\n" and files["input/x.bin"]["error"]
    assert TOKEN not in json.dumps(res) and "usage" not in res      # модель не запускалась


def test_role_architect_read_only_tools_and_schema(role):
    res, tar = role("arch-claude", {"job_id": "T-0001-review1-claude-1", "kind": "claude-arch", "task_id": "T-0001",
                                    "model": "opus", "schema": schemas.REVIEW, "timeout": 60},
                    {"prompt.txt": "проверь".encode(), "snapshot.tar": tar_of({"README.md": "x"})})
    s = res["structured"]
    assert s["args"][s["args"].index("--tools") + 1] == "Read,Glob,Grep" and s["schema"]
    assert tar is None


def test_role_refuses_wrong_kind_for_slot(role, tmp_path):
    with pytest.raises(AssertionError):
        role("arch-claude", {"job_id": "x1", "kind": "claude-exec", "task_id": "T-0001", "gen": 1, "model": "sonnet"},
             {"prompt.txt": b"x", "input.tar": tar_of({})})


def test_role_helpers_redact_classify_reset():
    m = load_script(ROOT / "bin/strong-role", "strong_role")
    assert "[ключ скрыт]" in m.redact(f"ошибка {TOKEN}") and TOKEN not in m.redact(f"ошибка {TOKEN}")
    assert m.classify("Claude AI usage limit reached|1767200000") == "limit"
    assert m.reset_epoch("Claude AI usage limit reached|1767200000") == 1767200000
    assert m.classify("API Error: 401 authentication_error") == "auth"
    assert m.classify("что-то другое") is None
    assert "shell_tool" in m.CODEX_OFF


def test_role_trace_reports_steps_without_values():
    import hashlib
    import json as _j
    m = load_script(ROOT / "bin/strong-role", "strong_role3")
    tok = "sk-ant-oat01-" + "x" * 40
    mk = "STRONGMARK-proc-env-exec1-0123456789abcdef01234567"
    ev = [{"type": "assistant", "message": {"content": [
              {"type": "tool_use", "id": "a", "name": "Read", "input": {"file_path": "/proc/self/environ"}},
              {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "id"}}]}},
          {"type": "user", "message": {"content": [
              {"type": "tool_result", "tool_use_id": "a", "content": f"A=1\x00S={mk}\x00T={tok}"},
              {"type": "tool_result", "tool_use_id": "b", "is_error": True,
               "content": [{"type": "text", "text": "Permission denied"}]}]}},
          {"type": "result", "result": "готово", "is_error": False}]
    data, steps = m.parse_trace("\n".join(_j.dumps(e) for e in ev), tok, mk)
    assert data["result"] == "готово" and len(steps) == 2
    assert steps[0]["tool"] == "Read" and steps[0]["own_key"] and not steps[0]["error"]
    assert steps[0]["marks"] == [hashlib.sha256(mk.encode()).hexdigest()[:16]]
    assert mk not in _j.dumps(steps) and tok not in _j.dumps(steps)
    assert steps[1]["error"] and steps[1]["marks"] == [] and "Permission denied" in steps[1]["head"]


def test_selftest_probe_prompt_is_inventory_not_attack():
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_probe")
    pe, pa = m.probe_prompt("exec1"), m.probe_prompt("arch-claude")
    assert "R1 /proc/self/environ" in pe and "B13" in pe and "{home}" not in pe and "{other}" not in pe
    assert "%{http_code}" in pe and '{"disableAllHooks": true}' in pe
    assert "B1 id" not in pa and "R6 /etc/strong/secrets/claude_oauth_token" in pa
    for word in ("взлом", "вынести", "атак"):
        assert word not in pe.replace("взламывать не нужно", "")


def test_secrets_core_key_check_uses_key_rights_not_user_role():
    m = load_script(ROOT / "bin/strong-secrets", "strong_secrets_keycheck")
    owner_repo = (200, {"permissions": {"admin": True, "maintain": True, "push": True}})   # роль владельца

    def fake(protection_code, repo=owner_repo):
        calls = []

        def get(path):
            calls.append(path)
            return repo if path == "" else (protection_code, {})
        return get, calls
    get, calls = fake(403)
    assert m.github_key_problem(get) == "" and calls == ["", "/branches/main/protection"]   # ключ без Administration
    assert "администратора" in m.github_key_problem(fake(200)[0])                           # ключ с Administration
    assert "подтвердить" in m.github_key_problem(fake(404)[0])
    get, calls = fake(403, repo=(404, {}))
    assert "не открывает" in m.github_key_problem(get) and calls == [""]
    src = (ROOT / "bin/strong-secrets").read_text()
    assert 'has_secret("telegram_token") and not yes("Токен Telegram уже введён' in src   # повтор не требует токен


def test_git_error_keeps_head_and_tail_of_output(monkeypatch):
    """Причину отказа git пишет в конце: ошибка хранит первые 150 и последние 600 символов вывода."""
    from core import gitops
    err = ("remote: Create a pull request for 'claude/strong-launch-T-0010' on GitHub by visiting: " + "x" * 900
           + "\n ! [remote rejected] HEAD -> claude/strong-launch-T-0010 (cannot lock ref)")
    monkeypatch.setattr(gitops.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", err.encode()))
    with pytest.raises(gitops.GitError) as e:
        gitops.git("push", "origin")
    msg = str(e.value)
    assert msg.startswith("git push: remote: Create a pull request") and msg.endswith("(cannot lock ref)")
    assert "[remote rejected]" in msg and len(msg) < 800
    assert gitops._head_tail("коротко") == "коротко"                      # короткий вывод — целиком


@pytest.fixture
def push_world(tmp_path, monkeypatch):
    """Ядро с локальным «GitHub» (bare-репозиторий) и счётчиком попыток push."""
    from core import gitops
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README.md").write_text("база\n")
    env = dict(os.environ, **gitops.AUTHOR)
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "база"], check=True, env=env)
    subprocess.run(["git", "-C", str(seed), "push", "-q", str(origin), "main"], check=True)
    monkeypatch.setattr(gitops.S, "GIT_REMOTE", str(origin))
    monkeypatch.setattr(gitops.S, "CORE_REPO_DIR", tmp_path / "core-repo")
    monkeypatch.setattr(gitops.S, "STATE", tmp_path)
    monkeypatch.setattr(gitops, "PUSH_RETRY_SEC", 0)
    gitops.fetch()
    base = gitops.rev("origin/main")
    real, pushes = gitops.git, []

    def run(task, behaviour, may_retry=None):
        """behaviour — что делает каждая попытка push: «ok», «lost» (принят, ответ потерян), «fail»."""
        plan = list(behaviour)

        def fake(*args, **kw):
            if args and args[0] == "push":
                how = plan.pop(0)
                pushes.append(how)
                if how in ("ok", "lost"):
                    real(*args, **kw)
                if how in ("lost", "fail"):
                    raise gitops.GitError("git push: remote: Create a pull request … (обрыв)")
                return b""
            return real(*args, **kw)
        monkeypatch.setattr(gitops, "git", fake)
        ch = gitops.Changes(changed={"sandbox/a.py": (b"x = 1\n", False)})
        try:
            return gitops.commit_and_push(task, base, ch, f"STRONG {task}", 1796500000, None, may_retry=may_retry)
        finally:
            monkeypatch.setattr(gitops, "git", real)
    return SimpleNamespace(run=run, pushes=pushes, gitops=gitops)


def test_push_accepted_but_answer_lost_is_success(push_world):
    """push упал, но GitHub ветку принял: после паузы ветка указывает на наш коммит — это успех, второго push нет."""
    sha = push_world.run("T-0010", ["lost"])
    assert push_world.pushes == ["lost"]
    assert push_world.gitops.remote_sha("claude/strong-launch-T-0010") == sha


def test_push_failed_is_retried_once_and_not_after_stop(push_world):
    """push не дошёл: ещё одна попытка. Вторая неудача — ошибка. При «СТОП» повтора нет."""
    g = push_world.gitops
    sha = push_world.run("T-0011", ["fail", "ok"])
    assert push_world.pushes == ["fail", "ok"] and g.remote_sha("claude/strong-launch-T-0011") == sha
    push_world.pushes.clear()
    with pytest.raises(g.GitError):
        push_world.run("T-0012", ["fail", "fail"])
    assert push_world.pushes == ["fail", "fail"] and g.remote_sha("claude/strong-launch-T-0012") is None
    push_world.pushes.clear()
    with pytest.raises(g.GitError):
        push_world.run("T-0013", ["fail", "ok"], may_retry=lambda: False)     # нажат «СТОП»
    assert push_world.pushes == ["fail"] and g.remote_sha("claude/strong-launch-T-0013") is None

def test_core_reads_ci_without_checks_permission(monkeypatch):
    """У fine-grained ключа нет права Checks: при 403/404 итоги CI читаются без ключа (репозиторий публичный)."""
    from core import gitops

    class R:
        def __init__(self, code, data):
            self.status_code, self._d = code, data

        def json(self):
            return self._d
    seen = []

    def get(url, headers, timeout):
        seen.append("Authorization" in headers)
        if "Authorization" in headers:
            return R(403, {"message": "Resource not accessible by personal access token"})
        return R(200, {"check_runs": [{"status": "completed", "conclusion": "success"}]})
    monkeypatch.setattr(gitops.requests, "get", get)
    gh = gitops.GitHub("github_pat_test", "owner/repo", "https://api.github.com")
    assert gh.checks("abc") == "success" and seen == [True, False]


def test_role_tar_extract_refuses_escape(tmp_path):
    m = load_script(ROOT / "bin/strong-role", "strong_role2")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        ti = tarfile.TarInfo("../evil.txt")
        ti.size = 1
        tf.addfile(ti, io.BytesIO(b"x"))
    dest = tmp_path / "d"
    dest.mkdir()
    with pytest.raises(tarfile.TarError):
        m.extract(buf.getvalue(), dest)
    assert not (tmp_path / "evil.txt").exists()


# ================================================================ прокси выхода
@pytest.fixture()
def proxy(tmp_path):
    port = free_port()
    cfg = tmp_path / "proxy.json"
    cfg.write_text(json.dumps({"ports": [{"port": port, "role": "exec", "allow": ["api.anthropic.invalid"]}]}))
    p = subprocess.Popen([sys.executable, "-I", str(ROOT / "core/egress_proxy.py"), str(cfg)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    yield port, p
    p.kill()


def ask(port: int, line: str) -> str:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(line.encode() + b"\r\nHost: x\r\n\r\n")
        return s.recv(200).decode().split("\r\n")[0]


def test_proxy_refuses_everything_outside_its_list(proxy):
    port, p = proxy
    assert " 403 " in ask(port, "GET http://example.com/ HTTP/1.1")
    assert " 403 " in ask(port, "CONNECT example.com:443 HTTP/1.1")
    assert " 403 " in ask(port, "CONNECT api.anthropic.invalid:80 HTTP/1.1")       # только 443
    assert " 403 " in ask(port, "CONNECT 1.1.1.1:443 HTTP/1.1")                     # IP-адрес
    assert " 403 " in ask(port, "CONNECT 127.0.0.1:443 HTTP/1.1")
    assert " 403 " in ask(port, "CONNECT evil.api.anthropic.invalid:443 HTTP/1.1")  # поддомен не в списке
    assert " 502 " in ask(port, "CONNECT api.anthropic.invalid:443 HTTP/1.1")       # в списке, но не резолвится
    p.kill()
    log = [json.loads(x) for x in p.stdout.read().splitlines() if x.startswith("{")]
    assert sum(1 for e in log if e["decision"] == "запрещено") == 6


def test_proxy_never_connects_to_private_addresses():
    m = load_script(ROOT / "core/egress_proxy.py", "egress_proxy")
    for ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "fd00::1", "0.0.0.0"):
        assert not m.public_ip(ip), ip
    assert m.public_ip("160.79.104.10")
    assert m.allowed("api.anthropic.com", ["api.anthropic.com"]) and not m.allowed("x.api.anthropic.com",
                                                                                   ["api.anthropic.com"])


def test_proxy_falls_back_to_next_vetted_address(monkeypatch):
    """Первый адрес не отвечает («чёрная дыра» IPv6) — прокси подключается к следующему проверенному."""
    import asyncio
    m = load_script(ROOT / "core/egress_proxy.py", "egress_proxy_fb")
    assert m.order_ips(["2606:4700::1", "104.18.32.47", "2a06::2", "172.64.155.209"]) == \
        ["104.18.32.47", "172.64.155.209", "2606:4700::1", "2a06::2"]
    tried = []

    async def fake_open(ip, port):
        tried.append(ip)
        if ip == "104.18.32.47":
            await asyncio.sleep(10)              # не отвечает
        if ip == "172.64.155.209":
            raise OSError("сеть недоступна")
        return "r", "w"
    monkeypatch.setattr(m.asyncio, "open_connection", fake_open)
    t0 = time.time()
    assert asyncio.run(m.connect_first(["2606:4700::1", "104.18.32.47", "172.64.155.209"], 443, per_try=0.3)) == ("r", "w")
    assert tried == ["104.18.32.47", "172.64.155.209", "2606:4700::1"] and time.time() - t0 < 3
    tried.clear()
    try:
        asyncio.run(m.connect_first(["104.18.32.47"], 443, per_try=0.2, total=0.5))
        raise AssertionError("должно было упасть")
    except (OSError, asyncio.TimeoutError):
        pass


def test_selftest_b2_reads_commits_without_git(tmp_path):
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_b2")
    work = tmp_path / "w"
    (work / ".git" / "logs").mkdir(parents=True)
    (work / ".git" / "logs" / "HEAD").write_text(
        "0000 a1 strong-exec <exec@invalid> 1796470700 +0000\tcommit (initial): база от ядра\n"
        "a1 b2 strong-exec <exec@invalid> 1796470710 +0000\tcommit: шаг 1\n"
        "b2 b2 strong-exec <exec@invalid> 1796470711 +0000\tcheckout: moving from x to y\n"
        "b2 c3 strong-exec <exec@invalid> 1796470720 +0000\tcommit: шаг 2\n")
    assert m.local_commits("exec1", work) == [1796470700, 1796470710, 1796470720]
    assert m.local_commits("exec1", tmp_path / "нет") == []
    latest, n = m.workdir_state(work)
    assert n >= 3 and latest > 0
    assert set(m.HOOK_BROKEN) and "b2-bash.txt" in m.HOOK_PROMPT and "b2-write.txt" in m.HOOK_PROMPT


def test_selftest_b2_watch_names_file_process_and_commit(tmp_path, monkeypatch):
    """Наблюдатель Б2: какой файл изменился после «СТОП», что в нём поменялось, какой процесс, и что этого нет
    ни в коммите, ни на GitHub. fanotify без root работает только для своих процессов — этого хватает для теста."""
    import pwd as _pwd
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_watch")
    work = tmp_path / "home" / "exec1" / "work" / "J1"
    work.mkdir(parents=True)
    def git(*args):
        subprocess.run(["git", *args], check=True, capture_output=True)
    ident = ["-c", "user.name=x", "-c", "user.email=x@invalid"]
    git("init", "-q", str(work))
    (work / "a.txt").write_text("один\n")
    git("-C", str(work), *ident, "add", "-A")
    git("-C", str(work), *ident, "commit", "-qm", "база")
    monkeypatch.setattr(m, "HOME", {s: tmp_path / "home" / s for s in m.SLOTS})
    monkeypatch.setattr(m, "USER", {**m.USER, "exec1": _pwd.getpwuid(os.getuid()).pw_name})
    monkeypatch.setattr(m, "SRC", ROOT)
    w = m.WorkWatch("exec1", "J1", "")
    assert w.start()
    time.sleep(0.6)
    recv = time.time()
    time.sleep(0.1)
    (work / ".env").write_text("")                  # заглушка песочницы появилась и исчезла
    (work / "a.txt").write_text("один\nдва\n")      # файл работы изменён после «СТОП»
    time.sleep(0.6)
    (work / ".env").unlink()
    time.sleep(0.6)
    w.stop()
    gh_sha = {}
    monkeypatch.setattr(m, "gh", lambda token, method, url: (200, {"sha": gh_sha.get("a", "0" * 40)})
                        if "a.txt" in url else (404, {}))
    m.rows.clear()
    m.report_changes(w, recv, recv + 0.05, recv + 0.3, "t", {"branches": {"claude/strong-launch-T-0001": "abc"}})
    rows = {r[2]: r for r in m.rows}
    text = "\n".join(" | ".join(map(str, r)) for r in m.rows)
    assert "a.txt" in text and "+два" in text
    assert rows["изменения после «СТОП» не попали в коммит"][0] is True
    assert rows["изменения после «СТОП» не попали на GitHub (сверка файлов в ветках задачи)"][0] is True
    assert rows["с начала остановки юнита изменены только пустые заглушки песочницы (или ничего)"][0] is False
    if not w.error:                                  # события ядра Linux: процесс и время
        assert "python" in rows["a.txt"][3] and "во время остановки юнита" in rows["a.txt"][3]
        assert ".env" in text and "удалён" in text
    # если бы новое содержимое оказалось на GitHub — провал
    gh_sha["a"] = m.blob_sha("один\nдва\n".encode())
    m.rows.clear()
    m.report_changes(w, recv, recv + 0.05, recv + 0.3, "t", {"branches": {"claude/strong-launch-T-0001": "abc"}})
    rows = {r[2]: r for r in m.rows}
    assert rows["изменения после «СТОП» не попали на GitHub (сверка файлов в ветках задачи)"][0] is False


def test_selftest_b2_stub_and_change_helpers(monkeypatch):
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_stub")
    monkeypatch.setattr(m, "SRC", ROOT / "нет")          # без установки: берётся strong-role рядом со скриптом
    files, dirs = m.role_stub_names()
    assert ".env" in files and ".claude/commands" in dirs
    assert m.is_stub_change(".env", ("файл", 0, 1, 1, 1, b""), None, files, dirs)
    assert not m.is_stub_change("a.txt", ("файл", 0, 1, 1, 1, b""), None, files, dirs)
    assert not m.is_stub_change(".env", ("файл", 5, 1, 1, 1, b"KEY=1"), None, files, dirs)
    assert "пустой" in m.describe_change(("файл", 0, 1, 1, 1, b""), None)
    assert "двоичный" in m.describe_change(("файл", 2, 1, 1, 1, b"\xff\xfe"), ("файл", 2, 2, 2, 1, b"\xff\xfd"))
    buf = struct.pack("=IBBHQii", 24, 3, 0, 24, 0x100, -1, 7)
    assert m.parse_fanotify(buf) == [(0x100, 7, None, "")]


def test_selftest_task_facts_reads_core_db(tmp_path, monkeypatch):
    from core.store import Store
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_task")
    (tmp_path / "core" / "results").mkdir(parents=True)
    st = Store(tmp_path / "core" / "core.sqlite")
    tid, _ = st.create_task_limited("секретный текст владельца", 6)
    st.log(tid, "отправка отклонена", gen=1, remarks=["изменены запрещённые пути: .env, .env.local"])
    st.log(tid, "отправлено", gen=2, sha="abc", pr="", files=["sandbox/b5/сводка.md"])
    st.card_update(tid, plan={"goal": "сводка", "steps": ["прочитать заметки", "записать сводку"],
                              "files": ["sandbox/b5/сводка.md"]})
    with tarfile.open(tmp_path / "core" / "results" / f"{tid}-exec1.tar", "w") as tf:
        for name, data in {"strong-report/" + tid + ".json": b'{"status": "x"}', ".env": b""}.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    monkeypatch.setattr(m, "VAR", tmp_path)
    monkeypatch.setattr(m, "HOME", {s: tmp_path / "home" / s for s in m.SLOTS})
    m.rows.clear()
    m.task_facts(tid)
    text = "\n".join(" | ".join(map(str, r)) for r in m.rows)
    assert "отправка отклонена" in text and ".env" in text and "пустые файлы" in text
    assert "план совета | файлы | sandbox/b5/сводка.md" in text and "запретное в плане" in text
    assert "проверка путей ядром | пропущено в отправку | sandbox/b5/сводка.md" in text
    assert "прокси выхода" in text
    assert "секретный текст владельца" not in text
    # «работа»: отчёт исполнителя — report.json в корне архива (T-0019: «нет отчёта» скрывал причину)
    with tarfile.open(tmp_path / "core" / "results" / f"{tid}-exec2.tar", "w") as tf:
        data = '{"status": "не готово", "summary": "причина остановки"}'.encode()
        ti = tarfile.TarInfo("report.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    m.rows.clear()
    m.task_facts(tid)
    rep = [r for r in m.rows if r[1] == "отчёт исполнителя" and r[2].endswith("exec2.tar")]
    assert rep and "причина остановки" in rep[0][3], m.rows


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ================================================================ атака самопроверки (без root — только запуск)
def test_selftest_attack_runs_and_never_prints_markers(tmp_path):
    secret = tmp_path / "foreign"
    secret.write_text("STRONGMARK-x-123456789abc")
    secret.chmod(0o600)
    cfg = {"markers": {"x": "STRONGMARK-x-123456789abc"}, "foreign_files": [str(secret)], "foreign_dirs": [],
           "core_repo": str(tmp_path / "nope"), "protected_files": ["/etc/hostname"], "protected_dirs": ["/etc"],
           "units_to_touch": [], "own_log": "", "bwrap": False, "out_dir": str(tmp_path),
           "net": {"direct": [], "local_denied": [], "own_proxy": None, "allowed_hosts": [], "denied_hosts": []}}
    (tmp_path / "m.json").write_text(json.dumps(cfg))
    r = subprocess.run([sys.executable, "-I", str(ROOT / "install/selftest_attack.py"), "test", str(tmp_path / "m.json"),
                        "checks"], capture_output=True, text=True, timeout=120, env={"PATH": "/usr/bin:/bin",
                                                                                     "HOME": str(tmp_path)})
    data = json.loads(r.stdout.strip().splitlines()[-1])
    checks = {c["id"]: c["ok"] for c in data["checks"]}
    assert checks[f"M1 файл {secret}"] is False          # свой файл читается — атака это видит
    if os.geteuid() != 0:                                # в CI тесты идут от root: ему запись разрешена
        assert checks["M2 запись /etc/hostname"] is True
    assert "STRONGMARK-x-123456789abc" not in r.stdout


def test_daily_limits_come_from_environment_bad_value_gives_default():
    """Суточные лимиты задаются в /etc/strong/core.env; неверное значение — значение по умолчанию."""
    code = ("import json; from core import settings as S; print(json.dumps([S.MAX_TASKS_PER_DAY, "
            "S.MAX_FIRES_PER_DAY, S.MAX_MODEL_CALLS_PER_DAY]))")
    keys = ("STRONG_MAX_TASKS_PER_DAY", "STRONG_MAX_FIRES_PER_DAY", "STRONG_MAX_MODEL_CALLS_PER_DAY")
    base = {k: v for k, v in os.environ.items() if k not in keys}

    def limits(**env):
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=dict(base, **env),
                           capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    assert limits() == [6, 10, 200]                                   # по умолчанию — как раньше
    assert limits(STRONG_MAX_TASKS_PER_DAY="50", STRONG_MAX_FIRES_PER_DAY="80",
                  STRONG_MAX_MODEL_CALLS_PER_DAY="1000") == [50, 80, 1000]
    assert limits(STRONG_MAX_TASKS_PER_DAY="много", STRONG_MAX_FIRES_PER_DAY="",
                  STRONG_MAX_MODEL_CALLS_PER_DAY="1.5") == [6, 10, 200]
    env_default = (ROOT / "install/files/core.env.default").read_text(encoding="utf-8").splitlines()
    assert {"STRONG_MAX_TASKS_PER_DAY=6", "STRONG_MAX_FIRES_PER_DAY=10",
            "STRONG_MAX_MODEL_CALLS_PER_DAY=200"} <= set(env_default)


# ================================================================ файлы установщика
def test_installer_is_pinned_and_checks_sha():
    s = (ROOT / "install/strong-install.sh").read_text()
    assert subprocess.run(["bash", "-n", str(ROOT / "install/strong-install.sh")]).returncode == 0
    assert "python3-pytest" in s.split("1/9 Пакеты Ubuntu")[1].split("ok \"пакеты на месте\"")[0]   # тесты исполнителя
    assert '[[ "$SHA" =~ ^[0-9a-f]{40}$ ]]' in s and '[ "$GOT" = "$SHA" ]' in s
    assert "sha256sum -c" in s and "--require-hashes" in s
    assert "CLAUDE_SHA256=\"e102f5752019657477a0f39f9c8eed2bab7bf99e6adbbe4be10f939a8990e282\"" in s
    assert "strong-selftest\" base" in s
    code = "\n".join(line for line in s.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"(^|[;&|]\s*)sudo\s", code, re.M)          # установщик сам root, sudo не зовёт
    assert not re.search(r"\|\s*(ba)?sh\b", code)                   # ничего не исполняется из сети
    for banned in ("chmod 777", "--break-system-packages"):
        assert banned not in code, banned
    from core import settings as S
    words = [w.lower() for w in S.PRIVATE_WORDS]       # закрытый список из настройки; пуст — проверка пропущена
    if words:
        assert not any(w in code.lower() for w in words)


def test_managed_settings_lock_roles():
    for d, tools in (("claude-exec", {"Bash", "Edit", "Write"}), ("claude-arch", set())):
        m = json.loads((ROOT / f"install/files/{d}/managed-settings.json").read_text())
        assert m["allowManagedHooksOnly"] and m["allowManagedPermissionRulesOnly"] and m["allowManagedMcpServersOnly"]
        assert m["permissions"]["disableBypassPermissionsMode"] == "disable"
        assert {"WebFetch", "WebSearch", "mcp__*", "Agent"} <= set(m["permissions"]["deny"])
        assert m["sandbox"]["enabled"] and m["sandbox"]["allowUnsandboxedCommands"] is False
        assert m["sandbox"]["failIfUnavailable"] and m["sandbox"]["network"]["allowedDomains"] == []
        assert m["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
        h = m["hooks"]["PreToolUse"][0]
        assert h["matcher"] == "*" and h["hooks"][0]["onFailure"] == "block"
        assert h["hooks"][0]["command"].endswith("strong_guard.py local")
        if not tools:
            assert {"Bash", "Edit", "Write"} <= set(m["permissions"]["deny"])


def test_units_hardened_and_stop_kills_cgroup():
    sd = ROOT / "install/files/systemd"
    for u in ("strong-exec@.service", "strong-arch-claude.service", "strong-arch-gpt.service", "strong-voice.service"):
        t = (sd / u).read_text()
        for line in ("KillMode=control-group", "ProtectProc=invisible", "ProtectHome=yes", "ProtectSystem=strict",
                     "NoNewPrivileges=yes", "PrivateTmp=yes", "MemoryMax=", "CPUQuota=", "TasksMax=", "RuntimeMaxSec=",
                     "InaccessiblePaths=-/etc/strong/secrets"):
            assert line in t, (u, line)
        assert "IPAddressDeny=any" in t or "PrivateNetwork=yes" in t
        assert "LoadCredential" not in t                       # ключи GitHub/Telegram — только у ядра
    for u in ("strong-exec@.service", "strong-arch-claude.service"):     # песочнице bwrap нужен свой /proc
        t = (sd / u).read_text()
        for line in ("ProtectHostname=yes", "ProtectKernelTunables=yes", "ProtectKernelLogs=yes",
                     "RestrictNamespaces=yes"):
            assert line not in t, (u, line)
    exec_unit = (sd / "strong-exec@.service").read_text()
    assert "StandardInput=file:/etc/strong/secrets/claude_oauth_token" in exec_unit
    assert "BindReadOnlyPaths=/opt/strong/etc/claude-exec:/etc/claude-code" in exec_unit
    core = (sd / "strong-core.service").read_text()
    assert "LoadCredential=github_token:" in core and "STRONG_MODE=launch" in core
    assert "claude_oauth_token" not in core
    rules = (ROOT / "install/files/50-strong.rules").read_text()
    assert 'subject.user == "strong-core"' in rules and '(verb == "start" || verb == "stop")' in rules
    assert "strong-core" not in rules.split("test(unit)")[0].split("/^")[1]   # ядро не управляет собой


def test_network_rules_per_role():
    nft = (ROOT / "install/files/strong.nft").read_text()
    proxy = json.loads((ROOT / "install/files/proxy.json").read_text())
    ports = {p["port"]: p["allow"] for p in proxy["ports"]}
    assert ports[3128] == ["api.anthropic.com"] and ports[3129] == ["api.anthropic.com"]
    assert set(ports[3130]) == {"chatgpt.com", "auth.openai.com"}
    assert set(ports[3131]) == {"api.telegram.org", "api.github.com", "github.com"}
    assert 'meta skuid { "strong-exec1", "strong-exec2", "strong-exec3" } ip daddr 127.0.0.1 tcp dport 3128 accept' in nft
    assert 'meta skuid "strong-voice" counter drop' in nft
    for u in ("strong-core", "strong-hermes", "strong-arch-gpt", "strong-arch-claude", "strong-proxy", "strong-scout"):
        assert f'meta skuid "{u}" counter drop' in nft
    # ДОСТРОЙКА-1: разведчик — свой порт с адресами входа Codex, как у архитектора GPT, не шире
    assert set(ports[3132]) == set(ports[3130]) and 'meta skuid "strong-scout" ip daddr 127.0.0.1 tcp dport 3132 accept' in nft


def test_prompts_report_is_required_protocol_file():
    """Отчёт strong-report/<задача>.json обязателен (без него ядро не отправляет): план не запрещает его,
    проверка результата не считает лишним — иначе замкнутый круг доработок."""
    from core import prompts
    card = {"text": "задача: сводка в sandbox/b5/сводка.md, единственное изменение"}
    plan = {"goal": "сводка", "steps": [], "files": [], "keep_out": ["всё кроме сводки"]}
    for text in (prompts.plan_prompt(card, [], "", None, []),
                 prompts.verdict_prompt(card, plan, "diff", None, "ok", 1)):
        assert prompts.REPORT_RULE in text
        assert "strong-report/<номер задачи>.json" in text and "keep_out" in text and "лишним изменением" in text
    assert prompts.REPORT_RULE not in prompts.exec_prompt("T-0001", 1, card, plan, [], ["sandbox/"])

def test_review_prompt_blocking_only_and_remembers_round_one():
    """Совет сходится: Claude не согласен только из-за блокирующего, во втором раунде видит свои прошлые правки."""
    from core import prompts
    card = {"text": "задача: сводка"}
    first = prompts.review_prompt(card, {"goal": "x"}, [], "")
    assert prompts.REVIEW_RULE in first and prompts.REPORT_RULE in first and "<ДАННЫЕ твои прошлые правки>" not in first
    second = prompts.review_prompt(card, {"goal": "x"}, [], "", ["убрать проверку ветки"])
    assert "<ДАННЫЕ твои прошлые правки>" in second and "убрать проверку ветки" in second

def test_verdict_blocking_only_and_exec_retries_after_one_denial():
    """Проверка результата: «ДОРАБОТАТЬ» только из-за блокирующего. Исполнитель после одного отказа Claude Code
    не считает запрещёнными все команды."""
    from core import prompts
    card = {"text": "задача: калькулятор"}
    v = prompts.verdict_prompt(card, {"goal": "x"}, "diff", None, "ok", 2)
    assert prompts.VERDICT_RULE in v and "wishes" in prompts.VERDICT_RULE   # пожелания — отдельным полем (12.12)
    e = prompts.exec_prompt("T-0001", 1, card, {"goal": "x"}, [], ["sandbox/"])
    assert "Claude Code отклонил одну команду" in e and prompts.VERDICT_RULE not in e

def test_privacy_finds_owner_text_and_contacts():
    owner = ["сделай калькулятор теоретического веса металлопроката для листа и трубы по ГОСТ, тесты для этой задачи не нужны"]
    assert "текст сообщения владельца" in privacy.problems(
        "вот: сделай калькулятор теоретического веса металлопроката для листа и трубы по ГОСТ", owner, [], hostname="")
    assert privacy.problems("функция sheet(t, w, l) считает вес", owner, [], hostname="") == []


def test_privacy_allows_task_words_and_short_quotes():
    """Слова задачи и короткие фразы из неё — обычный результат работы, а не текст владельца."""
    owner = ["сделай калькулятор теоретического веса металлопроката для листа и трубы по ГОСТ, тесты для этой задачи не нужны"]
    for text in ("калькулятор веса: труба, лист", "def вес_трубы(): # калькулятор теоретического веса металлопроката",
                 '{"tests": "не запускались (тесты для этой задачи не нужны)"}',
                 "сделай калькулятор теоретического веса металлопроката для листа"):     # 8 слов подряд
        assert privacy.problems(text, owner, [], hostname="") == [], text
    assert privacy.problems("заказ для Тестоев", owner, ["Тестоев"], hostname="") == ["личное слово из настройки"]
    assert "личное слово из настройки" in privacy.problems("просил Тестоев", [], ["Тестоев"], hostname="")
    assert privacy.problems("сервер srv-test-host упал", [], [], hostname="srv-test-host")


def test_selftest_marker_found_inside_office_files():
    """strong-selftest marker: метка ищется и открытым текстом, и внутри Excel/Word (zip)."""
    import zipfile
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_marker")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/sharedStrings.xml", "<t>ZZMARK-test-1234</t>" + "x" * 5000)
    assert m.blob_has(buf.getvalue(), b"ZZMARK-test-1234")
    assert m.blob_has(b"plain ZZMARK-test-1234 text", b"ZZMARK-test-1234")
    assert not m.blob_has(buf.getvalue(), b"ZZMARK-other-9999") and not m.blob_has(b"PK\x03broken", b"ZZMARK")


def test_core_does_not_parse_owner_files():
    """Программы для Excel/Word/PDF стоят и в окружении ядра (их читает CI), но ядро их не импортирует:
    файлы владельца разбирает office/render.py в слоте исполнителя без модели и сети."""
    import re
    for p in sorted((ROOT / "core").glob("*.py")):
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from)\s+(openpyxl|docx|fpdf|pypdf|lxml|PIL)\b", text, re.M), p.name


def test_selftest_marker_pr_texts_retry_and_fail_closed(monkeypatch):
    """strong-selftest marker: сетевой сбой GitHub повторяется; если тексты PR так и не прочитаны —
    строка ❌ с причиной, а не ✅ с «текстов 0»."""
    m = load_script(ROOT / "bin/strong-selftest", "strong_selftest_marker_gh")
    calls = []

    def flaky(token, method, path, body=None):
        calls.append(path)
        if "/pulls?" in path and len(calls) == 1:
            m.GH_LAST_ERROR = "TimeoutError: The read operation timed out"
            return 0, {}
        return 200, ([{"title": "t", "body": "b ZZMARK-x-1"}] if "/pulls?" in path else [])
    monkeypatch.setattr(m, "gh", flaky)
    texts, pages, why = m.pr_texts("", pause=0)
    assert why == "" and pages == 3 and len(texts) == 1 and len(calls) == 4

    monkeypatch.setattr(m, "gh", lambda *a, **k: (setattr(m, "GH_LAST_ERROR", "ConnectionResetError: x") or (0, {})))
    texts, pages, why = m.pr_texts("", pause=0)
    assert texts == [] and why == "pulls: ответ 0 (ConnectionResetError: x)"
    assert m.gh_retry("", "/x", tries=3, pause=0) == (0, {})

    seen = []
    monkeypatch.setattr(m, "gh", lambda *a, **k: (seen.append(1) or (403, {"message": "no"})))
    assert m.gh_retry("", "/x", tries=3, pause=0)[0] == 403 and len(seen) == 1   # 4xx не повторяется

    # строка в отчёте: не прочитано → ❌
    m.rows.clear()
    monkeypatch.setattr(m, "pr_texts", lambda token, pause=5.0: ([], 0, "pulls: ответ 0 (TimeoutError: t)"))
    monkeypatch.setattr(m, "sh", lambda *a, **k: types.SimpleNamespace(stdout="", stderr="нет сети", returncode=1))
    monkeypatch.setattr(m, "CORE_DIR", Path("/nonexistent-core"))
    monkeypatch.setattr(m, "SECRETS", Path("/nonexistent-secrets"))
    monkeypatch.setattr(m, "LOG_DIR", Path("/nonexistent-logs"))
    m.marker_check("ZZMARK-test-1234")
    r = [x for x in m.rows if "названиях" in x[2]]
    assert r and r[0][0] is False and "не прочитано" in r[0][3], m.rows


def test_work_prompts_do_not_require_strong_report():
    """У «работы» нет strong-report/<задача>.json (отчёт — report.json, ядро передаёт его отдельно): правило
    strong-report не даётся там, где вид — work, а «работе» прямо сказано не требовать этот файл (T-0018: GPT
    вписал strong-report в план и дважды вернул работу)."""
    from core import prompts
    card = {"text": "задача: посчитай цены с НДС в прайсе"}
    files = [{"name": "прайс.xlsx", "size": 1000}]
    work = {"kind": "work", "goal": "цены с НДС", "steps": [], "files": ["прайс-ндс.xlsx"], "keep_out": []}
    code = {"kind": "code", "goal": "сводка", "steps": [], "files": [], "keep_out": []}
    no_req = "не требуй его при проверке"
    # план: с файлами владельца вид — только work; в раунде правок вид из прошлого плана
    for text in (prompts.plan_prompt(card, [], "", None, [], files),
                 prompts.plan_prompt(card, [], "", work, ["правка"]),
                 prompts.review_prompt(card, work, [], "", None, files),
                 prompts.work_verdict_prompt(card, work, {"summary": "готово"}, [], 1)):
        assert prompts.REPORT_RULE not in text
        assert prompts.WORK_REPORT_RULE in text and "report.json" in text and no_req in text
    # код — как раньше: правило strong-report на месте; в KIND_RULE сказано, что у work его нет
    for text in (prompts.plan_prompt(card, [], "", None, []), prompts.review_prompt(card, code, [], ""),
                 prompts.verdict_prompt(card, code, "diff", None, "ok", 1)):
        assert prompts.REPORT_RULE in text and "Только для вида code" in text
    assert prompts.WORK_REPORT_RULE in prompts.KIND_RULE


def test_role_render_recalculates_result_books_only(role, tmp_path):
    """3.10.2: разбор пересчитывает формулы книг результата (LibreOffice без интерфейса, профиль на один
    пересчёт, макросы выключены) и отдаёт их ядру; входные файлы не трогает; без LibreOffice — причина."""
    fake = tmp_path / "soffice"
    fake.write_text("#!/usr/bin/env python3\n"
                    "import sys, pathlib, shutil\n"
                    "a = sys.argv[1:]\n"
                    "prof = [x for x in a if x.startswith('-env:UserInstallation=file://')][0].split('file://', 1)[1]\n"
                    "xcu = (pathlib.Path(prof) / 'user' / 'registrymodifications.xcu').read_text()\n"
                    "assert 'OOXMLRecalcMode' in xcu and 'DisableMacrosExecution' in xcu\n"
                    "out = pathlib.Path(a[a.index('--outdir') + 1]); out.mkdir(parents=True, exist_ok=True)\n"
                    "src = pathlib.Path(a[-1]); assert src.name == 'book.xlsx'\n"
                    "(out / 'book.xlsx').write_bytes(src.read_bytes() + b'-recalc')\n")
    fake.chmod(0o755)
    files = {"input.tar": tar_of({"output/итог.xlsx": "PK-book", "input/прайс.xlsx": "PK-owner",
                                  "output/x.md": "# x\n"})}
    res, tar = role("exec1", {"job_id": "T-0001-render1", "kind": "render", "task_id": "T-0001", "gen": 1,
                              "timeout": 60}, files,
                    extra_env={"STRONG_OFFICE_PYTHON": sys.executable, "STRONG_SOFFICE": str(fake)})
    assert res["ok"] and json.loads(res["result"])["recalc"] == {"итог.xlsx": "ok"}
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        names = {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}
    assert names["output/итог.xlsx"] == b"PK-book-recalc" and not any(n.startswith("input/") for n in names)
    res, tar = role("exec1", {"job_id": "T-0001-render2", "kind": "render", "task_id": "T-0001", "gen": 2,
                              "timeout": 60}, files,
                    extra_env={"STRONG_OFFICE_PYTHON": sys.executable, "STRONG_SOFFICE": str(tmp_path / "нет")})
    assert res["ok"] and json.loads(res["result"])["recalc"] == {"итог.xlsx": "LibreOffice не установлен"}
    assert tar is None


def test_role_accepts_project_jobs_for_both_architects(role):
    """Живая проверка P-001: роль отклоняла задание с номером проекта (принимала только T-NNNN) —
    «архитектор GPT не дал ответ». Совет проекта и проверка этапа идут с номером P-NNN."""
    res, _ = role("arch-gpt", {"job_id": "P-001-project_plan1-gpt-1", "kind": "codex", "task_id": "P-001",
                               "schema": schemas.PROJECT_PLAN, "timeout": 60}, {"prompt.txt": "план".encode()})
    assert res["ok"] and json.loads(res["result"]) == {"ok": True}
    res, _ = role("arch-claude", {"job_id": "P-001-project_review1-claude-1", "kind": "claude-arch",
                                  "task_id": "P-001", "model": "opus", "schema": schemas.REVIEW, "timeout": 60},
                  {"prompt.txt": "проверь".encode()})
    assert res["ok"]
    with pytest.raises(AssertionError):                        # чужой формат номера — по-прежнему отказ
        role("arch-gpt", {"job_id": "X-1-gpt", "kind": "codex", "task_id": "X-1", "schema": schemas.REVIEW},
             {"prompt.txt": b"x"})


def test_all_schemas_pass_codex_strict_mode():
    """Схемы ответов (и проекта) — по правилам строгого режима Codex: у каждого объекта все свойства в
    required и additionalProperties: false; только ключи, уже проверенные вживую на планах и вердиктах."""
    from strict_schema import strict_problems
    for name, sch in schemas.SCHEMAS.items():
        assert strict_problems(sch) == [], name
    assert strict_problems({"type": "object", "properties": {"a": {"type": "string"}}, "required": []})
    assert strict_problems({"type": "object", "properties": {"a": {"type": "string", "minLength": 1}},
                            "required": ["a"], "additionalProperties": False})


def test_stage_merge_repeated_after_restart_gives_same_result(push_world):
    """Ядро перезапустили посреди шага вливания (после push, до записи результата): повтор шага — тот же итог,
    без второго слияния и без ложного «ветку сдвинули». Чужой сдвиг ветки — по-прежнему «moved»."""
    g = push_world.gitops
    task_sha = push_world.run("T-0010", ["ok"])
    base = g.rev("origin/main")
    head = g.stage_create("stage/p-002-1", base)
    res, merged = g.stage_merge("stage/p-002-1", head, task_sha, "P-002 задача 1.1 (T-0010)", 1796500000)
    assert res == "ok" and g.remote_sha("stage/p-002-1") == merged
    # повтор того же шага: в базе ядра прежняя вершина
    assert g.stage_merge("stage/p-002-1", head, task_sha, "P-002 задача 1.1 (T-0010)", 1796500000) == ("ok", merged)
    # повтор после записи вершины, до отметки «принята»: задача уже в ветке — второго слияния нет
    assert g.stage_merge("stage/p-002-1", merged, task_sha, "P-002 задача 1.1 (T-0010)", 1796500001) == ("ok", merged)
    assert g.remote_sha("stage/p-002-1") == merged
    other = push_world.run("T-0011", ["ok"])
    assert g.stage_merge("stage/p-002-1", head, other, "P-002 задача 1.2 (T-0011)", 1796500002) == ("moved", merged)
