"""Флаг «СТОП/ИДИ», разрешения по задаче и поколению, заявка — на локальных git-репозиториях (без сети)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import flag, flagkeeper  # noqa: E402

HOOK = ROOT / ".claude" / "hooks" / "strong_guard.py"
REPO = "owner/sandbox"


def run(*args, cwd=None, env=None, input=None):
    return subprocess.run(list(args), cwd=cwd, env=env, input=input, capture_output=True, text=True, timeout=60)


@pytest.fixture()
def world(tmp_path):
    origin = tmp_path / "owner" / "sandbox.git"
    origin.parent.mkdir(parents=True)
    run("git", "init", "-q", "--bare", "-b", "main", str(origin))
    private_pem, public_pem = flag.generate_keypair()
    seed = tmp_path / "seed"
    run("git", "init", "-q", "-b", "main", str(seed))
    (seed / ".strong").mkdir()
    (seed / ".strong" / "flag_pubkey.pem").write_bytes(public_pem)
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    run("git", "add", ".", cwd=seed, env=env)
    run("git", "commit", "-qm", "init", cwd=seed, env=env)
    run("git", "push", "-q", str(origin), "main", cwd=seed, env=env)

    def session(name):
        d = tmp_path / name
        run("git", "clone", "-q", str(origin), str(d))
        tmp = tmp_path / f"tmp-{name}"
        tmp.mkdir()
        return d, dict(os.environ, TMPDIR=str(tmp))

    def publish(state, seq, tasks=None, now=None):
        flagkeeper.publish(tmp_path / "flagrepo", str(origin), private_pem, state, seq, REPO, tasks=tasks, now=now)

    return {"origin": origin, "private": private_pem, "public": public_pem, "session": session,
            "publish": publish, "tmp": tmp_path}


def hook(mode, cwd, env, payload=None):
    return run(sys.executable, str(HOOK), mode, cwd=cwd, env=env, input=json.dumps(payload or {}))


def claim(d, env, task, gen, sid="s"):
    return hook("claim", d, env, {"session_id": sid,
                                  "prompt": f"<routine-fire-payload>STRONG_TASK_ID={task}\nSTRONG_GEN={gen}\n"
                                            "ЗАДАНИЕ: x</routine-fire-payload>"})


def expire_cache(env):
    for f in Path(env["TMPDIR"]).glob("strong-guard-*.json"):
        data = json.loads(f.read_text())
        data["checked_at"] = 0
        f.write_text(json.dumps(data))


def test_core_verify():
    priv, pub = flag.generate_keypair()
    now = 1_800_000_000
    go = flag.sign(priv, "GO", 5, REPO, tasks={"T-1": 2}, now=now)
    assert flag.verify(pub, go, REPO, now=now)[0]
    assert flag.verify(pub, go, REPO, now=now, task="T-1", gen=2)[0]
    assert flag.verify(pub, go, REPO, now=now, task="T-1", gen=1)[1] == "задача или поколение запуска не разрешены"
    assert flag.verify(pub, go, REPO, now=now, task="T-9", gen=1)[1] == "задача или поколение запуска не разрешены"
    assert flag.verify(pub, go, REPO, now=now + flag.GO_TTL)[1] == "разрешение истекло"
    assert flag.verify(pub, go, REPO, now=now, min_seq=6)[1] == "старый флаг (повтор)"
    assert flag.verify(pub, go, "other/repo", now=now)[1] == "флаг от другого репозитория"
    stop = flag.sign(priv, "STOP", 6, REPO, tasks={"T-1": 2}, now=now)
    assert '"tasks":{}' in stop                       # у «СТОП» разрешений не бывает
    assert flag.verify(pub, stop, REPO, now=now)[1] == "СТОП владельца"
    forged = go.replace('"T-1":2', '"T-1":3')
    assert not flag.verify(pub, forged, REPO, now=now)[0]
    _, other_pub = flag.generate_keypair()
    assert flag.verify(other_pub, go, REPO, now=now)[1] == "подпись неверна"


def test_no_flag_blocks_claim(world):
    d, env = world["session"]("s1")
    r = claim(d, env, "T-0001", 1)
    assert r.returncode == 2 and "не начата" in r.stderr


def test_session_without_task_blocked(world):
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    r = hook("pretool", d, env)
    assert r.returncode == 2 and "без задачи" in r.stderr


def test_claim_then_work_then_stop(world):
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    assert claim(d, env, "T-0001", 1).returncode == 0
    assert hook("pretool", d, env).returncode == 0
    world["publish"]("STOP", 2)
    expire_cache(env)
    r = hook("pretool", d, env)
    assert r.returncode == 2 and "СТОП владельца" in r.stderr


def test_go_after_stop_does_not_resume_old_session(world):
    """«Продолжить» публикует «ИДИ» без старых задач — остановленный сеанс не оживает."""
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    assert claim(d, env, "T-0001", 1).returncode == 0
    world["publish"]("STOP", 2)
    world["publish"]("GO", 3, tasks={})
    expire_cache(env)
    r = hook("pretool", d, env)
    assert r.returncode == 2 and "не разрешены" in r.stderr
    world["publish"]("GO", 4, tasks={"T-0002": 1})   # новая задача не даёт права старому сеансу
    expire_cache(env)
    assert hook("pretool", d, env).returncode == 2


def test_old_generation_cannot_claim_or_work(world):
    late, env_late = world["session"]("late")
    world["publish"]("GO", 1, tasks={"T-0005": 1})
    assert claim(late, env_late, "T-0005", 1).returncode == 0
    world["publish"]("GO", 2, tasks={"T-0005": 2})       # ядро сделало повторный запуск, поколение 2
    expire_cache(env_late)
    assert hook("pretool", late, env_late).returncode == 2
    newer, env_new = world["session"]("newer")
    assert claim(newer, env_new, "T-0005", 1).returncode == 2    # поздний сеанс поколения 1 не начнёт
    assert claim(newer, env_new, "T-0005", 2).returncode == 0


def test_replay_of_old_go_rejected(world):
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    old = run("git", "rev-parse", "strong-flag", cwd=world["origin"]).stdout.strip()
    world["publish"]("GO", 2, tasks={"T-0001": 1})
    assert claim(d, env, "T-0001", 1).returncode == 0          # увидел seq=2
    run("git", "update-ref", "refs/heads/strong-flag", old, cwd=world["origin"])  # робот вернул старый «ИДИ»
    expire_cache(env)
    r = hook("pretool", d, env)
    assert r.returncode == 2 and "повтор" in r.stderr


def test_expired_go_blocks(world):
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1}, now=int(time.time()) - flag.GO_TTL - 5)
    r = claim(d, env, "T-0001", 1)
    assert r.returncode == 2 and "истекло" in r.stderr


def test_forged_flag_blocks(world):
    d, env = world["session"]("s1")
    evil_priv, _ = flag.generate_keypair()
    flagkeeper.publish(world["tmp"] / "evil", str(world["origin"]), evil_priv, "GO", 99, REPO, tasks={"T-0001": 1})
    r = claim(d, env, "T-0001", 1)
    assert r.returncode == 2 and "подпись неверна" in r.stderr


def test_claim_only_one_session_wins(world):
    world["publish"]("GO", 1, tasks={"T-0007": 1})
    sessions = [world["session"](f"s{i}") for i in range(4)]
    results = [None] * len(sessions)

    def go(i):
        d, env = sessions[i]
        results[i] = claim(d, env, "T-0007", 1, sid=f"sess-{i}")

    threads = [threading.Thread(target=go, args=(i,)) for i in range(len(sessions))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    codes = sorted(r.returncode for r in results)
    assert codes == [0, 2, 2, 2], [r.stderr for r in results]
    assert all("уже выполняется" in r.stderr for r in results if r.returncode == 2)


def test_claim_ignores_prompt_without_task(world):
    d, env = world["session"]("s1")
    assert hook("claim", d, env, {"prompt": "обычный вопрос", "session_id": "x"}).returncode == 0


def test_claim_without_generation_blocked(world):
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    r = hook("claim", d, env, {"prompt": "STRONG_TASK_ID=T-0001", "session_id": "x"})
    assert r.returncode == 2 and "поколения" in r.stderr
