"""PR (2), часть 2а — сквозные проверки через настоящее ядро (режим launch): закрытое хранилище проекта, копия CRM
командой «импорт CRM» и регрессия песочницы при нескольких хранилищах.

«GitHub» — локальные голые репозитории (песочница owner/sandbox, закрытое owner/office, CRM owner/crm), API,
Telegram и роли — поддельные (test_launch.py). Данные выдуманные.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
import test_launch as L  # noqa: E402
from test_launch import OWNER, approve, env  # noqa: E402,F401
import test_projects as P  # noqa: E402

PRIV, CRM = "owner/office", "owner/crm"
PRIV_KEY, CRM_KEY = "github_pat_" + "m" * 40, "github_pat_" + "r" * 40


def bare_with(env, name: str, files: dict[str, str]) -> Path:
    root = env["origin"].parent.parent                    # …/owner/sandbox.git → …
    bare = root / f"{name}.git"
    L.git("init", "-q", "--bare", "-b", "main", str(bare))
    seed = root / f"seed-{name.replace('/', '_')}"
    L.git("init", "-q", "-b", "main", str(seed))
    for path, text in files.items():
        (seed / path).parent.mkdir(parents=True, exist_ok=True)
        (seed / path).write_text(text)
    L.git("add", "-A", cwd=seed)
    L.git("-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "init", cwd=seed)
    L.git("push", "-q", str(bare), "main", cwd=seed)
    return bare


def start_private(env, **extra):
    root = env["origin"].parent.parent
    L.W.repo_private = {PRIV: True, CRM: True}
    env["start"](STRONG_REPOS=f"{PRIV}:private", STRONG_CRM_REPO=CRM, STRONG_GIT_REMOTE_TEMPLATE=f"{root}/{{repo}}.git",
                 GITHUB_TOKEN_PRIVATE=PRIV_KEY, GITHUB_TOKEN_CRM_RO=CRM_KEY, STRONG_IMPORT_EXCLUDE="othersys,chat-bot",
                 **extra)
    env["pair"]()


def heads(bare: Path) -> list[str]:
    return L.git("--git-dir", str(bare), "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


def test_commercial_project_goes_to_private_repo_only(env):
    """Развилки 1 и 5: проект без пометки «учебный» — в закрытом office; задачи и ветка этапа — там, не в песочнице;
    в закрытом хранилище фразы владельца и закрытые слова не блокируют (API подтверждает «закрыто»); кнопок нет."""
    closed = bare_with(env, PRIV, {"README.md": "офис продаж\n"})
    order = ("офис продаж металлопроката для менеджера Тестоев: этап 1 — модули расчёта веса, этап 2 — общая таблица "
             "и сводный отчёт для отдела продаж")

    def exec_fn(job, tree):
        t = job["task_id"]
        tree[f"sandbox/mod_{t}.py"] = f'"""{order}"""\nVALUE = 1\n'
        tree[f"strong-report/{t}.json"] = L.report(t)
    start_private(env)
    L.W.project_plans = [P.PPLAN]
    L.W.exec_fn = exec_fn
    L.W.say(OWNER, "Проект: " + order)
    L.W.wait_sent("Проект P-001 принят")
    card = L.W.wait_sent("P-001 · проект «справочник»", timeout=60)
    assert f"Хранилище: {PRIV} — закрытое." in card["text"] and "ОТКРЫТОЕ" not in card["text"]
    L.W.press(OWNER, card["markup"]["inline_keyboard"][0][0]["callback_data"])
    L.W.wait_sent("Проект P-001 утверждён")
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)
    texts = L.W.texts()
    assert not any("Запустить исполнителя?" in t for t in texts)
    assert not any("текст сообщения владельца" in t or "личное слово" in t for t in texts)
    in_closed, in_sandbox = heads(closed), heads(env["origin"])
    assert "stage/p-001-1" in in_closed and any(h.startswith("claude/strong-launch-T-") for h in in_closed)
    assert not any(h.startswith(("stage/", "claude/strong-launch-")) for h in in_sandbox)
    assert all(PRIV in pr["url"] for pr in L.W.prs.values())
    # знания закрытого проекта не попадают в задания обычных задач песочницы
    # знания закрытого проекта не попадают в совет обычной задачи песочницы
    m = len(L.W.sent)
    L.W.say(OWNER, "задача: в песочнице сделай калькулятор веса металла")
    tid = L.W.wait_sent("принята. Сообщу", after=m)["text"].split()[1]
    L.W.card(tid)
    plain = [j for j in L.W.jobs if j["job"].get("task_id") == tid and j["job"]["kind"] in ("codex", "claude-arch")]
    assert plain and all("Тестоев" not in j["files"]["prompt.txt"].decode() for j in plain)
    assert all("strong-launch-T-0001" not in j["files"]["prompt.txt"].decode() for j in plain)


def test_sandbox_task_and_stop_go_unchanged_with_several_repos(env):
    """Регрессия песочницы (обязательна по ответу на развилки): при нескольких хранилищах обычная задача «код» идёт
    как раньше — кнопка, PR в песочнице, ключ песочницы; «стоп»/«/go» и защита main — как раньше."""
    closed = bare_with(env, PRIV, {"README.md": "офис продаж\n"})
    start_private(env)
    main_before = L.git("--git-dir", str(env["origin"]), "rev-parse", "main").strip()
    L.W.say(OWNER, "задача: в песочнице сделай калькулятор веса металла")
    L.W.wait_sent("Задача T-0001 принята")
    approve("T-0001")
    done = L.W.wait_sent("T-0001 готово ✅", timeout=60)["text"]
    assert f"https://github.com/{L.REPO}/pull/1" in done
    assert "claude/strong-launch-T-0001" in heads(env["origin"]) and heads(closed) == ["main"]
    assert L.git("--git-dir", str(env["origin"]), "rev-parse", "main").strip() == main_before
    L.W.say(OWNER, "стоп")
    L.W.wait_sent("СТОП. Новые запуски запрещены")
    n = len(L.W.sent)
    L.W.say(OWNER, "задача: ещё один калькулятор")
    L.W.wait_sent("СТОП", after=n)                                   # при «СТОП» задачи не ставятся
    L.W.say(OWNER, "/go")
    L.W.wait_sent("Продолжаю.")
    L.W.say(OWNER, "задача: в песочнице сделай калькулятор трубы")
    L.W.wait_sent("Задача T-0002 принята")
    assert L.git("--git-dir", str(env["origin"]), "rev-parse", "main").strip() == main_before


def test_crm_copy_command_end_to_end(env):
    """Этап 0 (3.5 / 5.9): «импорт CRM» → ключ CRM только для чтения → проверка содержимого → архитектор Claude по
    списку → оба архитектора по копии → ветка import в office и PR владельцу. В копии нет ключей, .env, .github,
    части других систем и данных; истории CRM нет; в CRM ничего не записано."""
    closed = bare_with(env, PRIV, {"README.md": "офис продаж\n"})
    crm = bare_with(env, CRM, {
        "README.md": "CRM\n", "src/app.js": "export const app = 1;\n", ".env": "SECRET=" + "x" * 20 + "\n",
        ".github/workflows/ci.yml": "on: push\n", "othersys-app/index.js": "bot\n",
        "src/token.js": "const t = 'ghp_" + "t" * 36 + "';\n", "db/dump.sql": "INSERT INTO clients VALUES (1);\n",
        "src/contacts.js": "export const SUPPORT = 'support@crm-demo.kz';\n"})
    crm_before = L.git("--git-dir", str(crm), "for-each-ref").strip()
    L.W.import_reviews = [{"exclude": [], "keep": ["src/contacts.js"], "notes": "служебный адрес компании"}]
    start_private(env)
    L.W.say(OWNER, "импорт CRM")
    assert "Укажите, из какой ветки" in L.W.wait_sent("Укажите, из какой ветки")["text"]   # main — не по умолчанию
    L.W.say(OWNER, "импорт CRM из main")
    L.W.wait_sent("I-001: делаю копию CRM (main) в office")
    done = L.W.wait_sent("Копия CRM готова ✅", timeout=120)["text"]
    assert "I-001" in done and f"https://github.com/{PRIV}/pull/" in done
    crm_main = L.git("--git-dir", str(crm), "rev-parse", "main").strip()
    assert f"Источник: {CRM}, ветка main, коммит {crm_main}." in done
    files = L.git("--git-dir", str(closed), "ls-tree", "-r", "--name-only", "import").split()
    assert sorted(files) == ["README.md", "src/app.js", "src/contacts.js"]
    assert L.git("--git-dir", str(closed), "rev-list", "--count", "import").strip() == "2"     # main + копия
    assert L.git("--git-dir", str(crm), "for-each-ref").strip() == crm_before                 # CRM не тронута
    pr = L.W.prs["import"]
    assert pr["base"] == "main" and "src/token.js" in pr["body"] and "ghp_" not in pr["body"]
    jobs = [j["job"]["job_id"] for j in L.W.jobs]
    assert any("-import_review1-claude" in j for j in jobs)
    assert any("-import_verdict1-gpt" in j for j in jobs) and any("-import_verdict1-claude" in j for j in jobs)
    review = next(j for j in L.W.jobs if "-import_review1-claude" in j["job"]["job_id"])
    snap = L.untar(review["files"]["snapshot.tar"])
    assert "src/app.js" in snap and "src/token.js" not in snap and ".env" not in snap
    log = json.dumps(env["rows"]("SELECT data FROM task_log WHERE task_id='I-001'"), ensure_ascii=False)
    assert "ghp_" not in log and "x" * 20 not in log
    n = len(L.W.sent)
    L.W.say(OWNER, "импорт CRM из main")
    assert "уже сделана и проверена" in L.W.wait_sent("Копия CRM в office", after=n)["text"]


def test_crm_copy_refused_without_keys(env):
    bare_with(env, PRIV, {"README.md": "офис продаж\n"})
    root = env["origin"].parent.parent
    L.W.repo_private = {PRIV: True, CRM: True}
    env["start"](STRONG_REPOS=f"{PRIV}:private", STRONG_CRM_REPO=CRM, STRONG_GIT_REMOTE_TEMPLATE=f"{root}/{{repo}}.git",
                 STRONG_IMPORT_EXCLUDE="othersys")
    env["pair"]()
    L.W.say(OWNER, "импорт CRM из main")
    msg = L.W.wait_sent("Не введены ключи")["text"]
    assert "github_token_crm_ro" in msg and "github_token_private" in msg and "strong-secrets" in msg
    assert not subprocess.run(["git", "--git-dir", str(root / f"{PRIV}.git"), "rev-parse", "--verify", "import"],
                              capture_output=True).returncode == 0
