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
from conftest import hang_hook  # noqa: E402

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

    yield {"origin": origin, "private": private_pem, "public": public_pem, "session": session,
           "publish": publish, "tmp": tmp_path}
    (origin / "release-hang").touch()       # зависшие проверки «GitHub» отпускаются вместе с тестом


def hook(mode, cwd, env, payload=None):
    return run(sys.executable, str(HOOK), mode, cwd=cwd, env=env, input=json.dumps(payload or {}))


def claim(d, env, task, gen, sid="s"):
    return hook("claim", d, env, {"session_id": sid,
                                  "prompt": f"<routine-fire-payload>STRONG_TASK_ID={task}\nSTRONG_GEN={gen}\n"
                                            "ЗАДАНИЕ: x</routine-fire-payload>"})


def load_guard():
    import importlib.util
    spec = importlib.util.spec_from_file_location("strong_guard", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def expire_cache(env):
    for f in Path(env["TMPDIR"]).glob("strong-guard-*.json"):
        data = json.loads(f.read_text())
        data["checked_at"] = 0
        f.write_text(json.dumps(data))


def freshen_cache(env):
    """Память хука о проверке — как будто она была только что (тест не зависит от скорости машины)."""
    for f in Path(env["TMPDIR"]).glob("strong-guard-*.json"):
        data = json.loads(f.read_text())
        data["checked_at"] = int(time.time()) + 60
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


def bash(command):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}


READ = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "a.py"}}


def test_stop_blocks_terminal_at_once_and_everything_within_cache_window(world):
    """Этап А (9.2): задача из 8 шагов за 27 с прошла мимо блока — удачная проверка помнилась 30 с.
    Ответ GPT на отчёт (п. 1): память о проверке (5 с) — только для чтения и правки файлов;
    перед ЛЮБОЙ командой терминала и перед внешними действиями флаг читается заново."""
    guard = load_guard()
    assert guard.CHECK_EVERY <= 5
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    assert claim(d, env, "T-0001", 1).returncode == 0
    seq = 1
    for blocked in (bash("python -m pytest -q tests/sandbox"), bash("ls -la"), bash("git add -A && git commit -m x"),
                    {"tool_name": "mcp__github__push_files", "tool_input": {}},
                    {"tool_name": "WebFetch", "tool_input": {"url": "https://example.com"}},
                    {"tool_name": "Agent", "tool_input": {"prompt": "x"}}, {"tool_name": "НовыйИнструмент"}, {}):
        world["publish"]("GO", seq + 1, tasks={"T-0001": 1})
        assert hook("pretool", d, env, blocked).returncode == 0, blocked   # при «ИДИ» действие разрешено
        seq += 2
        world["publish"]("STOP", seq)
        freshen_cache(env)
        # сразу после «СТОП», память о проверке ещё свежая: чтение файла проходит, остальное — нет
        assert hook("pretool", d, env, READ).returncode == 0, blocked
        r = hook("pretool", d, env, blocked)
        assert r.returncode == 2 and "СТОП владельца" in r.stderr, blocked
        # отказ запомнен: теперь не проходит ничего
        assert hook("pretool", d, env, READ).returncode == 2


def test_stop_blocks_any_action_after_cache_window(world):
    guard = load_guard()
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    assert claim(d, env, "T-0001", 1).returncode == 0
    world["publish"]("STOP", 2)
    time.sleep(guard.CHECK_EVERY + 1)                 # настоящее ожидание, без правки памяти хука
    r = hook("pretool", d, env, {"tool_name": "Edit", "tool_input": {"file_path": "a.py"}})
    assert r.returncode == 2 and "СТОП владельца" in r.stderr


def test_fresh_check_rules():
    """Память о проверке — только для перечисленных действий с файлами. Всё остальное, включая
    незнакомое и пустое, — со свежей проверкой: правило не зависит от полноты списка «опасного»."""
    guard = load_guard()
    for c in ("git push origin HEAD", "gh pr merge 4", "ls -la", "python -m pytest -q tests/sandbox",
              "cat .gitignore", "curl https://example.com", "python -c 'import subprocess'", ""):
        assert guard.needs_fresh_check(bash(c)), c
    for name in ("mcp__github__push_files", "mcp__github__get_file_contents", "mcp__любой__инструмент",
                 "WebFetch", "WebSearch", "Agent", "Task", "Skill", "BashOutput", "KillShell", "PowerShell",
                 "read", "Read ", "НовыйИнструмент"):
        assert guard.needs_fresh_check({"tool_name": name, "tool_input": {}}), name
    for data in ({}, {"tool_name": None, "tool_input": None}, {"tool_name": ""}, {"tool_name": ["Read"]},
                 {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": "git push"}):
        assert guard.needs_fresh_check(data), data
    for name in ("Read", "Glob", "Grep", "Edit", "MultiEdit", "Write", "NotebookEdit", "TodoWrite"):
        assert not guard.needs_fresh_check({"tool_name": name, "tool_input": {"command": "git push"}}), name


def test_no_connection_blocks_even_with_recent_permission(world):
    """Ответ GPT на отчёт (п. 1): при отсутствии связи — запрет. Раньше недавнее «ИДИ»
    продлевалось до конца срока разрешения (до 2 минут)."""
    d, env = world["session"]("s1")
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    assert claim(d, env, "T-0001", 1).returncode == 0
    assert hook("pretool", d, env, bash("ls")).returncode == 0
    world["origin"].rename(world["origin"].with_name("gone.git"))        # связь с репозиторием пропала
    try:
        freshen_cache(env)
        assert hook("pretool", d, env, READ).returncode == 0             # чтение файла — пока память свежая
        r = hook("pretool", d, env, bash("python -m pytest -q"))
        assert r.returncode == 2 and "нет связи" in r.stderr
        assert hook("pretool", d, env, READ).returncode == 2             # отказ запомнен
        expire_cache(env)
        r = hook("pretool", d, env, READ)
        assert r.returncode == 2 and "нет связи" in r.stderr
    finally:
        world["origin"].with_name("gone.git").rename(world["origin"])
    assert hook("pretool", d, env, bash("ls")).returncode == 0           # связь вернулась — работа продолжается


def run_main(guard, mode, monkeypatch, stdin="{}"):
    import io
    import signal
    monkeypatch.setattr(sys, "argv", ["strong_guard.py", mode])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    try:
        with pytest.raises(SystemExit) as e:
            guard.main()
    finally:
        signal.alarm(0)
    return e.value.code


def test_hook_failure_blocks_instead_of_allowing(monkeypatch, capsys, tmp_path):
    """Claude Code при коде выхода 1 действие РАЗРЕШАЕТ. Любая ошибка самого хука должна давать код 2.
    До исправления зависший git давал TimeoutExpired → код 1 → действие проходило."""
    guard = load_guard()
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    def boom(*a, **k):
        raise RuntimeError("неожиданная ошибка")

    monkeypatch.setattr(guard, "guard", boom)
    assert run_main(guard, "pretool", monkeypatch) == 2
    assert "сбой проверки флага: RuntimeError" in capsys.readouterr().err
    assert run_main(guard, "claim", monkeypatch, json.dumps(
        {"prompt": "STRONG_TASK_ID=T-0001\nSTRONG_GEN=1", "session_id": "x"})) == 2
    assert run_main(guard, "pretool", monkeypatch, "не json") == 2
    assert run_main(guard, "нет-такого-режима", monkeypatch) == 2


def test_hook_gives_up_before_claude_code_timeout(monkeypatch, capsys, tmp_path):
    """Истёкшее время хука Claude Code запретом не считает. Хук сам выходит с кодом 2 раньше."""
    guard = load_guard()
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(guard, "BUDGET", {"pretool": 1})
    monkeypatch.setattr(guard, "guard", lambda **k: time.sleep(30))
    started = time.time()
    assert run_main(guard, "pretool", monkeypatch) == 2
    assert time.time() - started < 5
    assert "TimeoutError" in capsys.readouterr().err


def test_hanging_git_is_a_refusal_not_a_crash(monkeypatch):
    guard = load_guard()

    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(guard.subprocess, "run", hang)
    assert guard.git("fetch").returncode == 124
    monkeypatch.setattr(guard.time, "sleep", lambda s: None)
    assert guard.fetch_flag({}) == (None, None, "нет связи с репозиторием или нет ветки флага")


def test_settings_block_on_hook_failure():
    """Вторая линия: Claude Code сам блокирует действие, если хук не запустился или прерван по времени."""
    guard = load_guard()
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    for event, mode in (("PreToolUse", "pretool"), ("UserPromptSubmit", "claim")):
        (entry,) = [h for group in hooks[event] for h in group["hooks"]]
        assert entry["onFailure"] == "block" and entry["command"].endswith(f"strong_guard.py\" {mode}")
        assert guard.BUDGET[mode] < entry["timeout"], "хук должен сдаться раньше, чем его прервёт Claude Code"
    assert hooks["PreToolUse"][0]["matcher"] == "*"
    worst_fetch = guard.FETCH_TRIES * guard.FETCH_TIMEOUT + guard.FETCH_TRIES
    assert worst_fetch < guard.BUDGET["pretool"]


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


def hang_on_go(origin, seconds):
    """«GitHub» зависает только на флаге «ИДИ» (см. conftest.hang_hook)."""
    hook_file = origin / "hooks" / "pre-receive"
    hook_file.write_text(hang_hook(seconds))
    hook_file.chmod(0o755)


def origin_flag(world):
    return run("git", "--git-dir", str(world["origin"]), "show", "strong-flag:flag.txt").stdout


def test_stop_aborts_a_hanging_go_publication(world):
    """Ответ GPT на второй коммит PR #5 (п. 2): «ИДИ» сформирован и висит в отправке, приходит «СТОП».
    Отправку «ИДИ» можно прервать сразу; на GitHub «ИДИ» не появляется ни сейчас, ни позже."""
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    hang_on_go(world["origin"], 30)
    errors = {}

    def go():
        try:
            flagkeeper.publish(world["tmp"] / "flagrepo", str(world["origin"]), world["private"], "GO", 2, REPO,
                               tasks={"T-0001": 1})
        except Exception as e:
            errors["go"] = e

    t = threading.Thread(target=go)
    t.start()
    time.sleep(1.5)                                   # «ИДИ» висит в отправке
    started = time.time()
    assert flagkeeper.abort_go() is True
    t.join(5)
    assert not t.is_alive() and isinstance(errors.get("go"), flagkeeper.Superseded), errors
    assert time.time() - started < 5
    assert '"seq":1' in origin_flag(world)           # прерванный «ИДИ» не дошёл
    world["publish"]("STOP", 3)                       # «СТОП» уходит сразу: хук держит только «ИДИ»
    assert '"state":"STOP"' in origin_flag(world) and '"seq":3' in origin_flag(world)
    time.sleep(2)
    assert '"seq":3' in origin_flag(world)           # и позже «ИДИ» поверх «СТОП» не появился
    assert flagkeeper.abort_go() is False             # прерывать больше нечего


def test_go_publication_has_a_time_limit(world):
    hang_on_go(world["origin"], 30)
    started = time.time()
    with pytest.raises(RuntimeError, match="нет ответа"):
        flagkeeper.publish(world["tmp"] / "flagrepo", str(world["origin"]), world["private"], "GO", 1, REPO,
                           push_timeout=2)
    assert time.time() - started < 8


def test_flag_is_not_sent_if_mode_changed_before_push(world):
    world["publish"]("STOP", 1)
    with pytest.raises(flagkeeper.Superseded):
        flagkeeper.publish(world["tmp"] / "flagrepo", str(world["origin"]), world["private"], "GO", 2, REPO,
                           still_current=lambda: False)
    assert '"state":"STOP"' in origin_flag(world) and '"seq":1' in origin_flag(world)


def test_stop_between_last_check_and_push_registration(world):
    """Ответ GPT на третий коммит PR #5: «СТОП» записан в базу сразу после последней проверки режима,
    но до того, как отправка «ИДИ» зарегистрирована. Прерывание не должно промахнуться: оно ждёт
    регистрации (общий замок с проверкой) и обрывает отправку; «ИДИ» на GitHub не появляется."""
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    hang_on_go(world["origin"], 30)
    aborted = {}
    stopper = threading.Thread(target=lambda: aborted.update(result=flagkeeper.abort_go()))

    def still_current():
        stopper.start()          # проверка уже решила «режим прежний», и тут приходит «СТОП»
        stopper.join(0.5)
        return True

    started = time.time()
    with pytest.raises(flagkeeper.Superseded):
        flagkeeper.publish(world["tmp"] / "flagrepo", str(world["origin"]), world["private"], "GO", 2, REPO,
                           tasks={"T-0001": 1}, still_current=still_current, push_timeout=5)
    stopper.join(5)
    assert aborted.get("result") is True
    assert time.time() - started < 5
    assert '"seq":1' in origin_flag(world)           # прерванный «ИДИ» не дошёл
    assert flagkeeper.abort_go() is False


def test_abort_during_ref_update_leaves_no_stale_lock(world):
    """Задача 18 (решение GPT по PR #7): «СТОП» прерывает отправку «ИДИ» ровно в тот момент, когда
    «GitHub» уже записывает ссылку и держит замок. Раньше в тестах прерывание убивало и приёмную
    сторону: замок refs/heads/strong-flag.lock оставался навсегда, и следующий «СТОП» не уходил.
    Теперь приёмная сторона, как сервер GitHub, сама доводит запись и снимает замок; «СТОП» с
    бо́льшим номером ложится поверх."""
    origin = world["origin"]
    world["publish"]("GO", 1, tasks={"T-0001": 1})
    hook_file = origin / "hooks" / "reference-transaction"       # запись ссылки идёт 3 с под замком
    hook_file.write_text("#!/bin/sh\n[ \"$1\" = prepared ] || exit 0\n"
                         "grep -q refs/heads/strong-flag || exit 0\n"
                         "[ -e slow-update ] || exit 0\ntouch in-update\nsleep 3\nexit 0\n")
    hook_file.chmod(0o755)
    (origin / "slow-update").touch()
    errors = {}

    def go():
        try:
            flagkeeper.publish(world["tmp"] / "flagrepo", str(origin), world["private"], "GO", 2, REPO,
                               tasks={"T-0001": 1})
        except Exception as e:
            errors["go"] = e

    t = threading.Thread(target=go)
    t.start()
    end = time.time() + 15
    while time.time() < end and not (origin / "in-update").exists():
        time.sleep(0.05)
    assert (origin / "in-update").exists(), "запись ссылки не началась"
    assert flagkeeper.abort_go() is True                         # отправка оборвана посреди записи
    t.join(10)
    assert not t.is_alive() and isinstance(errors.get("go"), flagkeeper.Superseded), errors
    (origin / "slow-update").unlink()
    lock = origin / "refs" / "heads" / "strong-flag.lock"
    end = time.time() + 15
    while time.time() < end and lock.exists():
        time.sleep(0.1)
    assert not lock.exists(), "на «GitHub» остался замок после прерванной отправки"
    world["publish"]("STOP", 3)
    text = origin_flag(world)
    assert '"state":"STOP"' in text and '"seq":3' in text, text
