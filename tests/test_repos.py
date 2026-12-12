"""ПРОЕКТНЫЙ РЕЖИМ, PR (2), часть 2а: несколько хранилищ, ключ на хранилище, закрытое хранилище, копия CRM.

Без сети: «GitHub» — локальные голые репозитории, API — поддельный класс. Данные выдуманные (номера карт —
тестовые, ИИН — с верной контрольной цифрой, но выдуманный).
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import gitops, importer, privacy, projects, repos, settings as S  # noqa: E402
from core.store import Store  # noqa: E402

SANDBOX, PRIV, CRM = "o/sandbox", "o/office", "o/crm"
FAKE_IIN = "900101300017"           # выдуманный: дата 01.01.1990, контрольная цифра верная


def git(*args, cwd=None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """Песочница (открытая), office (закрытая) и CRM (только чтение) — локальные «GitHub»."""
    gh_dir = tmp_path / "gh"
    for name in (SANDBOX, PRIV):
        bare = gh_dir / f"{name}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", "-b", "main", str(bare))
        seed = tmp_path / f"seed-{name.replace('/', '_')}"
        git("init", "-q", "-b", "main", str(seed))
        (seed / "README.md").write_text(f"{name}\n")
        git("add", "-A", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "init", cwd=seed)
        git("push", "-q", str(bare), "main", cwd=seed)
    monkeypatch.setattr(S, "REPO", SANDBOX)
    monkeypatch.setattr(S, "REPOS", f"{PRIV}:private,{CRM}:private,bad name:private")
    monkeypatch.setattr(S, "CRM_REPO", CRM)
    monkeypatch.setattr(S, "GIT_REMOTE", str(gh_dir / f"{SANDBOX}.git"))
    monkeypatch.setattr(S, "GIT_REMOTE_TEMPLATE", str(gh_dir) + "/{repo}.git")
    monkeypatch.setattr(S, "STATE", tmp_path / "state")
    monkeypatch.setattr(S, "CORE_REPO_DIR", tmp_path / "state" / "repo")
    monkeypatch.setattr(S, "PRIVATE_WORDS", ["Тестоев"])
    monkeypatch.setattr(S, "IMPORT_EXCLUDE", OTHERS)
    monkeypatch.setenv("GITHUB_TOKEN_PRIVATE", "github_pat_" + "m" * 40)
    monkeypatch.setenv("GITHUB_TOKEN_CRM_RO", "github_pat_" + "r" * 40)
    (tmp_path / "state").mkdir()
    api = SimpleNamespace(private={SANDBOX: False, PRIV: True, CRM: True}, prs=[], info={})

    class FakeGitHub:
        def __init__(self, token, repo_name, api_url):
            self.repo, self.token = repo_name, token

        def visibility(self):
            v = api.private.get(self.repo)
            return "unknown" if v is None else ("private" if v else "public")

        def info(self):
            return api.info.get(self.repo, {"default_branch": "main", "private": api.private.get(self.repo)})

        def create_pr(self, head, base, title, body):
            api.prs.append({"repo": self.repo, "head": head, "base": base, "title": title, "body": body,
                            "token": self.token})
            return f"https://github.com/{self.repo}/pull/{len(api.prs)}"

        def checks(self, sha):
            return "none"
    monkeypatch.setattr(gitops, "GitHub", FakeGitHub)
    st = Store(tmp_path / "state" / "core.sqlite")
    sent: list[str] = []
    flags = {"stopped": False}
    from core import launch
    monkeypatch.setattr(launch, "ctx", SimpleNamespace(
        store=st, tg=SimpleNamespace(send=lambda chat, text, **k: sent.append(text)), owner_chat=lambda: 1,
        is_stopped=lambda: flags["stopped"], event=lambda *a, **k: None))
    return SimpleNamespace(st=st, api=api, sent=sent, gh=gh_dir, tmp=tmp_path, flags=flags)


def raw(step):
    return getattr(step, "__wrapped__", step)


# ================================================================ список хранилищ и ключи
def test_registry_visibility_tokens_and_crm_never_a_project_repo(world):
    reg = repos.registry()
    assert set(reg) == {SANDBOX, PRIV}                  # CRM и неверная запись — не хранилища проектов
    assert reg[SANDBOX].visibility == "public" and reg[SANDBOX].token_name == "github_token"
    assert reg[PRIV].visibility == "private" and reg[PRIV].token_name == "github_token_private"
    assert reg[PRIV].token() == "github_pat_" + "m" * 40
    crm = repos.crm()
    assert crm.read_only and crm.token_name == "github_token_crm_ro"
    assert repos.private_repos() == [reg[PRIV]]
    assert reg[PRIV].dir != reg[SANDBOX].dir                       # у каждого своя локальная копия


def test_key_of_each_repo_goes_only_to_its_address(monkeypatch):
    """Развилка 2: ключ хранилища — только для его адреса (git сам выбирает заголовок по адресу)."""
    monkeypatch.setattr(S, "REPO", SANDBOX)
    monkeypatch.setattr(S, "REPOS", f"{PRIV}:private")
    monkeypatch.setattr(S, "CRM_REPO", CRM)
    monkeypatch.setattr(S, "GIT_REMOTE", f"https://github.com/{SANDBOX}.git")
    monkeypatch.setattr(S, "GIT_REMOTE_TEMPLATE", "https://github.com/{repo}.git")
    monkeypatch.setenv("GITHUB_TOKEN_PRIVATE", "github_pat_" + "m" * 40)
    monkeypatch.setenv("GITHUB_TOKEN_CRM_RO", "github_pat_" + "r" * 40)
    for k in [k for k in os.environ if k.startswith("GIT_CONFIG_")]:
        monkeypatch.delenv(k)
    env = dict(os.environ)
    monkeypatch.setattr(os, "environ", env)                    # install_git_auth пишет сюда, не в окружение тестов
    gitops.install_git_auth("ghs_" + "s" * 36, S.GIT_REMOTE)

    def header(url: str, extra: dict) -> str:
        r = subprocess.run(["git", "config", "--get-urlmatch", "http.extraheader", url], capture_output=True,
                           text=True, env=dict(env, **extra))
        return r.stdout.strip()
    closed, crm = repos.get(PRIV), repos.crm()
    import base64
    sandbox_h = base64.b64encode(b"x-access-token:ghs_" + b"s" * 36).decode()
    closed_h = base64.b64encode(("x-access-token:github_pat_" + "m" * 40).encode()).decode()
    assert sandbox_h in header(f"https://github.com/{SANDBOX}.git", {})
    assert header(f"https://github.com/{PRIV}.git", {}) == ""            # ключ песочницы в office не уходит
    assert header("https://github.com/other/repo.git", {}) == ""
    assert closed_h in header(f"https://github.com/{PRIV}.git", closed.git_env())
    assert sandbox_h not in header(f"https://github.com/{PRIV}.git", closed.git_env())
    assert header(f"https://github.com/{CRM}.git", closed.git_env()) == ""  # ключ office в CRM не уходит
    assert closed_h not in header(f"https://github.com/{SANDBOX}.git", closed.git_env())
    assert "r" * 40 not in str(closed.git_env()) and "m" * 40 not in str(crm.git_env())
    assert repos.default().git_env() == {"GIT_TERMINAL_PROMPT": "0"}     # песочница — как раньше


def test_crm_is_read_only_for_every_write(world):
    crm = repos.crm()
    with pytest.raises(gitops.GitError, match="только чтение"):
        gitops.writable(crm)
    with pytest.raises(gitops.GitError, match="только чтение"):
        gitops.stage_create("stage/p-001-1", "a" * 40, r=crm)
    with pytest.raises(gitops.GitError, match="только чтение"):
        gitops.stage_merge("stage/p-001-1", "a" * 40, "b" * 40, "m", 1, r=crm)
    with pytest.raises(gitops.GitError, match="только чтение"):
        gitops.commit_and_push("T-0001", "a" * 40, gitops.Changes(), "m", 1, None, r=crm)


# ================================================================ выбор хранилища проекта (развилка 1)
def test_commercial_project_only_private_open_only_when_owner_says_so(world, monkeypatch):
    r, why = projects.choose_repo("офис продаж офис продаж на базе CRM, этапы по плану")
    assert r.name == PRIV and not why
    for text in ("справочник металлопроката в песочнице", "учебный проект: калькулятор", "открытый проект: пример"):
        r, _ = projects.choose_repo(text)
        assert r.name == SANDBOX and r.visibility == "public"
    r, _ = projects.choose_repo("учебный разбор кода в office")              # названо закрытое — оно
    assert r.name == PRIV
    monkeypatch.setattr(S, "REPOS", "")
    r, why = projects.choose_repo("офис продаж офис продаж на базе CRM")
    assert r is None and "только в закрытом хранилище" in why and "учебный" in why


def _project(world, repo=PRIV, vis="private", status="идёт"):
    st = world.st
    pid = st.project_create("офис", "цель", repo, vis, "t")
    st.card_update(pid, text="Проект: офис продаж Тестоев")
    st.project_update(pid, status=status, stage_no=1, plan={"stages": [{"no": 1, "title": "база", "tasks": []}]},
                      budget={"tasks_per_day": 15, "fires_per_day": 40, "arch_per_day": 150, "claude_share": 20})
    return pid


# ================================================================ закрытое хранилище: API перед каждой отправкой
def test_private_repo_relaxes_owner_texts_only_while_api_says_private(world):
    pid = _project(world)
    assert projects.privacy_rules(world.st, pid) == ([], [])
    assert projects.push_allowed(world.st, pid) == (True, "private")
    owner, words = projects.privacy_rules(world.st, pid)
    assert privacy.problems("офис продаж Тестоев", owner, words) == []          # закрытые слова — нет
    assert "номер карты" in privacy.problems("карта 4111 1111 1111 1111", owner, words)    # карты — всегда
    assert "ключ GitHub" in privacy.problems("ghp_" + "a" * 36, owner, words)               # ключи — всегда
    pub = _project(world, SANDBOX, "public")
    assert projects.privacy_rules(world.st, pub) == (None, ["Тестоев"])                     # открытое — как раньше
    world.api.private[PRIV] = False                                       # хранилище стало открытым
    assert projects.push_allowed(world.st, pid) == (False, "public")
    assert world.st.project(pid)["status"] == "остановлен"
    assert any("стало ОТКРЫТЫМ" in t for t in world.sent)
    assert projects.halted(pid)
    n = len(world.sent)
    projects.push_allowed(world.st, pid)
    assert len(world.sent) == n                                            # сообщение — один раз
    world.api.private[PRIV] = None                                        # API не ответил — не отправляем
    assert projects.push_allowed(world.st, pid)[0] is False


def test_private_project_stage_branch_goes_to_its_repo_with_api_check(world):
    pid = _project(world)
    res = raw(projects.step_stage_open)(pid, 1)
    assert res["ok"]
    closed_heads = git("--git-dir", str(world.gh / f"{PRIV}.git"), "branch", "--list")
    sandbox_heads = git("--git-dir", str(world.gh / f"{SANDBOX}.git"), "branch", "--list")
    assert "stage/p-001-1" in closed_heads and "stage/p-001-1" not in sandbox_heads
    pid2 = _project(world)
    world.api.private[PRIV] = False                                       # стало открытым — ветка не создаётся
    assert raw(projects.step_stage_open)(pid2, 1) == {"ok": False, "stopped": True}
    assert "stage/p-002-1" not in git("--git-dir", str(world.gh / f"{PRIV}.git"), "branch", "--list")


def test_project_repo_not_in_list_is_refused(world, monkeypatch):
    pid = _project(world)
    monkeypatch.setattr(S, "REPOS", "")
    with pytest.raises(gitops.GitError, match="нет в списке"):
        projects.repo_of(world.st, pid)


def test_mandate_code_without_button_in_private_repo_of_project(world):
    """3.2: в закрытом хранилище проекта «код» по мандату проекта — без кнопки (проверка кодом)."""
    st = world.st
    pid = _project(world)
    m = st.mandate_put(projects.project_scope(pid), "мандат")
    st.mandate_approve(m["id"], m["sha256"][:8], 1)
    st.project_update(pid, mandate_id=m["id"])
    tid, _ = st.create_task_limited("задача проекта", 50)
    st.card_update(tid, project=pid, plan_hash="h", kind="code")
    assert projects.mandate_source(st, tid, 1).startswith(f"мандат проекта {pid}")
    st.project_update(pid, visibility="public")                            # мандат и список расходятся — кнопка
    assert projects.mandate_source(st, tid, 1) is None


# ================================================================ знания других проектов
def test_recent_tasks_do_not_carry_other_projects_knowledge(world):
    st = world.st
    secret = _project(world)                                     # закрытый офис продаж
    open_p = _project(world, SANDBOX, "public")                  # учебный
    ids = {}
    for name, pid in (("closed", secret), ("open", open_p), ("plain", None)):
        tid, _ = st.create_task_limited(f"задача {name}", 50)
        st.card_update(tid, result_summary=f"итог {name}", **({"project": pid} if pid else {}))
        ids[name] = tid
    plain = {t["id"] for t in st.recent_tasks()}
    assert ids["closed"] not in plain and {ids["open"], ids["plain"]} <= plain
    learner = {t["id"] for t in st.recent_tasks(project=open_p)}
    assert ids["closed"] not in learner and ids["open"] in learner
    own = {t["id"] for t in st.recent_tasks(project=secret)}
    assert ids["closed"] in own and ids["open"] not in own


# ================================================================ копия CRM: проверка содержимого
OTHERS = ["othersys", "chat-bot", "hostx"]        # выдуманные названия «других систем владельца» (настройка сервера)


def test_scan_text_finds_keys_cards_iin_phones_emails_without_values(monkeypatch):
    monkeypatch.setattr(S, "IMPORT_EXCLUDE", OTHERS)
    text = "\n".join(["const a = 1;", "token = 'ghp_" + "a" * 36 + "'", "card: 4111 1111 1111 1111",
                      f"iin: {FAKE_IIN}", "phone: +7 701 123 45 67", "mail: ivan.petrov@mail.kz",
                      "logo: logo@2x.png", "demo: user@example.com", "id: 123456789012",
                      "DB=postgres://app:Sup3rPass@db:5432/x", "url: postgres://app:${DB_PASS}@db/x",
                      "label = 'Пароль'", "othersys bridge"])
    f = importer.scan_text(text)
    assert f["ключ или токен"] == [2] and f["номер карты"] == [3] and f["ИИН"] == [4]
    assert f["телефон"] == [5] and f["e-mail"] == [6] and f["возможный пароль"] == [2, 10]   # не ${…} и не подпись
    assert f[importer.OTHER] == [13]
    assert not importer._iin_ok("123456789012")
    assert "4111" not in str(f) and FAKE_IIN not in str(f)


def test_name_rules(monkeypatch):
    monkeypatch.setattr(S, "IMPORT_EXCLUDE", OTHERS)
    nr = importer.name_rule
    assert nr(".github/workflows/ci.yml", "100644", 10)[0] == "hard"
    assert nr(".env", "100644", 10)[0] == "hard" and nr("app/.env.production", "100644", 10)[0] == "hard"
    assert nr(".env.example", "100644", 10) is None
    assert nr("config/server.pem", "100644", 10)[0] == "hard" and nr(".npmrc", "100644", 10)[0] == "hard"
    other = ("hard", "часть другой системы владельца")
    assert nr("othersys-app/index.js", "100644", 10) == other and nr("bots/chat_bot/x.js", "100644", 10) == other
    assert nr("hostx.toml", "100644", 10) == other and nr("src/chatbot.js", "100644", 10) == other
    monkeypatch.setattr(S, "IMPORT_EXCLUDE", [])
    assert nr("othersys-app/index.js", "100644", 10) is None       # названий в коде нет — только из настройки
    assert nr("link", "120000", 10)[0] == "hard" and nr("vendor/lib", "160000", 0)[0] == "hard"
    assert nr("db/dump.sql", "100644", 10) == ("soft", "данные (.sql)")
    assert nr("prisma/migrations/001/migration.sql", "100644", 10) is None
    assert nr("public/uploads/a.png", "100644", 10)[0] == "soft"
    assert nr("src/app.js", "100644", 60 * 1024 * 1024)[0] == "hard"
    assert nr("src/app.js", "100644", 10) is None


def test_name_rules_deploy_and_backup_mechanisms_never_copied(monkeypatch):
    """Условия GPT §5: механизмы боевой выкладки и резервного копирования — hard по имени; ops/, scripts/ — решает
    архитектор (в копию по умолчанию идут, но показываются ему отдельным списком)."""
    monkeypatch.setattr(S, "IMPORT_EXCLUDE", OTHERS)
    nr = importer.name_rule
    deploy = ("hard", importer.DEPLOY)
    for path in ("nixpacks.toml", "Procfile", "railway.json", "railway.toml", "fly.toml", "render.yaml", "vercel.json",
                 "netlify.toml", "docker-compose.yml", "docker-compose.prod.yaml", "Dockerfile", "api/Dockerfile.prod",
                 "deploy/run.sh", "infra/deployment/db-backup.yml", "Deploy/x.ts"):
        assert nr(path, "100644", 10) == deploy, path
    for path in ("ops/backup.sh", "scripts/deploy-prod.sh", "scripts/build.js", "src/deployStatus.tsx",
                 "docs/docker.md", "render.yml.example"):
        assert nr(path, "100644", 10) is None, path
    assert importer.suspects(["ops/backup.sh", "scripts/build.js", "src/app.js", "tools/pg_dump.sh",
                              "src/deployStatus.tsx"]) == ["ops/backup.sh", "scripts/build.js", "tools/pg_dump.sh",
                                                           "src/deployStatus.tsx"]


def test_js_imports_are_resolved_to_repo_paths():
    text = "\n".join(["import { a } from '../deploy/backup';", "import './side.css';", "export * from \"./b.js\";",
                      "const c = require('./lib/c');", "const d = await import('@/x/d');", "import React from 'react';",
                      "import {", "  e,", "} from '/root/e'"])
    got = importer.js_imports("src/app/main.ts", text)
    assert got == [[1, "src/deploy/backup"], [2, "src/app/side.css"], [3, "src/app/b.js"], [4, "src/app/lib/c"],
                   [5, "src/x/d"], [5, "x/d"], [9, "root/e"]]
    assert importer.js_imports("src/app.py", "from './x' import y") == []
    entries = {"src/app/b.ts": 1, "src/app/lib/c/index.js": 1, "x/d.tsx": 1}
    assert importer._resolve(entries, "src/app/b.js") == "src/app/b.ts"
    assert importer._resolve(entries, "src/app/lib/c") == "src/app/lib/c/index.js"
    assert importer._resolve(entries, "x/d") == "x/d.tsx" and importer._resolve(entries, "nope") is None


# ================================================================ копия CRM: целиком, без истории
def make_crm(world, extra: dict | None = None) -> None:
    bare = world.gh / f"{CRM}.git"
    git("init", "-q", "--bare", "-b", "main", str(bare))
    w = world.tmp / "crm-src"
    git("init", "-q", "-b", "main", str(w))
    old = w / "src" / "old.js"
    old.parent.mkdir(parents=True)
    old.write_text("const leaked = 'ghp_" + "z" * 36 + "';\n")       # был в истории, удалён — в копию не идёт
    git("add", "-A", cwd=w)
    git("-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "old", cwd=w)
    old.unlink()
    files = {
        "README.md": "CRM\n", "src/app.js": "export const app = 1;\n",
        "src/contacts.js": "export const SUPPORT = 'support@crm-demo.kz';\n",
        "src/client.js": f"// клиент {FAKE_IIN}\n", "src/pay.js": "const c = '4111111111111111';\n",
        "src/token.js": "const t = 'ghp_" + "t" * 36 + "';\n", ".env": "SECRET=" + "x" * 20 + "\n",
        ".env.example": "SECRET=\n", ".github/workflows/ci.yml": "on: push\n",
        "config/server.pem": "-----BEGIN PRIVATE KEY-----\n", "othersys-app/index.js": "bot\n",
        "hostx.toml": "[deploy]\n", "db/dump.sql": "INSERT INTO clients VALUES ('Иван');\n",
        "db/schema.sql": "CREATE TABLE products (id int);\n",
        "prisma/migrations/001/migration.sql": "CREATE TABLE t (id int);\n", "docs/clients.csv": "a,b\n",
        "src/bridge.js": "// see othersys docs\n",
        **(extra or {}),
    }
    for path, text in files.items():
        (w / path).parent.mkdir(parents=True, exist_ok=True)
        (w / path).write_text(text)
    (w / "public").mkdir()
    (w / "public" / "logo.png").write_bytes(b"\x89PNG\0\0binary")
    git("add", "-A", cwd=w)
    git("-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "now", cwd=w)
    git("push", "-q", str(bare), "main", cwd=w)
    git("checkout", "-q", "-b", "work/integration", cwd=w)                # ветка, которую может назвать владелец
    (w / "src" / "integration.js").write_text("export const next = 2;\n")
    git("add", "-A", cwd=w)
    git("-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "integration", cwd=w)
    git("push", "-q", str(bare), "work/integration", cwd=w)


def run_import(world, review=None, verdicts=("ПРИНЯТЬ",), source="main"):
    st = world.st
    r = raw(importer.step_import_start)(f"импорт CRM из {source}", 1)
    assert r["ok"], r
    iid = r["iid"]
    assert raw(importer.step_import_fetch)(iid)["ok"]
    raw(importer.step_import_scan)(iid)
    raw(importer.step_import_snapshot)(iid, "review")
    raw(importer.step_import_review)(iid, review or {"exclude": [], "keep": [], "notes": ""})
    raw(importer.step_import_snapshot)(iid, "final1")
    return iid, st


def tree_of(world, ref: str) -> dict:
    out = subprocess.run(["git", "--git-dir", str(world.gh / f"{PRIV}.git"), "archive", ref],
                         capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(out)) as tf:
        return {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}


def test_crm_copy_without_history_secrets_data_and_other_systems(world, monkeypatch):
    """3.5 / 5.9: копия — текущее состояние без истории; ключи, .env, .github, сертификаты, части других систем, данные — нет;
    находки (ИИН, e-mail) — по решению архитектора; ключи и карты — никогда, даже если архитектор «оставил»."""
    from core import memory
    monkeypatch.setattr(memory, "KNOW", world.tmp / "state" / "knowledge")
    make_crm(world)
    live = _project(world)                                             # проект в этом хранилище уже идёт
    iid, st = run_import(world, review={
        "exclude": [], "notes": "служебный адрес компании — не данные клиента",
        "keep": ["src/contacts.js", "db/schema.sql", "src/token.js", "src/pay.js", ".env", "public/logo.png"]})
    d = importer.load(iid)
    assert d["hard"][".env"].startswith("файл настроек") and d["hard"]["othersys-app/index.js"] == "часть другой системы владельца"
    assert set(d["findings"]["src/token.js"]) == {"ключ или токен"} and "ИИН" in d["findings"]["src/client.js"]
    assert "public/logo.png" in d["binary"]
    assert d["keep"] == ["db/schema.sql", "src/contacts.js"]           # ключ, карта, .env — оставить нельзя
    # снимок для архитектора — только локально, только текст; данные и находки с ключами в него не попали
    snap = subprocess.run(["git", "-C", str(repos.get(PRIV).dir), "archive", d["snapshots"]["final1"]],
                          capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(snap)) as tf:
        names = set(tf.getnames())
    assert "src/app.js" in names and "src/token.js" not in names and "public/logo.png" not in names
    res = raw(importer.step_import_push)(iid)
    assert res["ok"], res
    files = tree_of(world, "import")
    assert set(files) == {"README.md", "src/app.js", "src/contacts.js", "db/schema.sql",
                          "prisma/migrations/001/migration.sql", ".env.example", "public/logo.png"}
    assert files["README.md"] == b"CRM\n"                              # CRM поверх main хранилища
    log = git("--git-dir", str(world.gh / f"{PRIV}.git"), "log", "--format=%s", "import")
    assert log.splitlines()[1:] == ["init"]                            # один коммит поверх main: истории CRM нет
    for ref in git("--git-dir", str(world.gh / f"{PRIV}.git"), "for-each-ref", "--format=%(refname)").split():
        assert "strong-import" not in ref                              # служебные ссылки не ушли
    objs = git("--git-dir", str(world.gh / f"{PRIV}.git"), "rev-list", "--objects", "--all")
    old_blob = subprocess.run(["git", "hash-object", "--stdin"], input="const leaked = 'ghp_" + "z" * 36 + "';\n",
                              capture_output=True, text=True, check=True).stdout.strip()
    assert old_blob not in objs                                        # ключ из истории CRM в хранилище не попал
    assert "src/old.js" not in objs and "src/token.js" not in objs and ".env\n" not in objs
    pr = world.api.prs[-1]
    assert pr["repo"] == PRIV and pr["head"] == "import" and pr["base"] == "main"
    assert pr["token"] == "github_pat_" + "m" * 40                     # PR — ключом office
    assert "src/token.js" in pr["body"] and "ghp_" not in pr["body"]
    # отчёт импорта (дополнение к 2а): источник с SHA, исключённое с причиной, находки сканера без значений
    crm_main = git("--git-dir", str(world.gh / f"{CRM}.git"), "rev-parse", "main").strip()
    body = pr["body"]
    assert f"Источник: {CRM}, ветка main, коммит {crm_main}." in body
    assert "- .env — файл настроек" in body and "- src/token.js — найдено: ключ или токен" in body
    assert "- othersys-app/index.js — часть другой системы владельца" in body
    assert "- src/client.js — ИИН: строки 1 — не перенесено" in body
    assert "- src/contacts.js — e-mail: строки 1 — в копии (оставил архитектор)" in body
    assert FAKE_IIN not in body and "4111" not in body and "support@" not in body
    assert body == (world.tmp / "state" / "import" / f"{iid}.md").read_text()
    assert crm_main in git("--git-dir", str(world.gh / f"{PRIV}.git"), "log", "-1", "--format=%B", "import")
    rec = json.loads(st.get(f"import_record:{PRIV}"))
    assert rec["source"] == "main" and rec["crm_sha"] == crm_main and rec["commit"] == res["sha"]
    dec = st.card(live)["decisions"]                                   # в память идущего проекта
    assert dec[-1]["topic"] == "копия CRM" and crm_main in dec[-1]["text"]
    assert "## Копия CRM (этап 0)" in memory.render_project(st, live) and crm_main in memory.render_project(st, live)
    assert st.get(f"import_verified:{PRIV}") == res["sha"]
    assert raw(importer.step_import_push)(iid)["ok"]                   # повтор после сбоя — тот же итог
    # этап 1 офис продаж — от проверенной копии (развилка 11); новый проект видит источник в файле памяти
    pid = _project(world)
    assert crm_main in memory.render_project(st, pid)
    assert raw(projects.step_stage_open)(pid, 1)["ok"]
    assert st.stage(pid, 1)["base_sha"] == res["sha"]


def test_crm_copy_not_sent_when_repo_is_public_or_stop(world):
    make_crm(world)
    iid, st = run_import(world)
    world.flags["stopped"] = True
    assert raw(importer.step_import_push)(iid) == {"ok": False, "why": "stopped"}
    world.flags["stopped"] = False
    world.api.private[PRIV] = False
    res = raw(importer.step_import_push)(iid)
    assert not res["ok"] and "нужно закрытое" in res["why"]
    assert "import" not in git("--git-dir", str(world.gh / f"{PRIV}.git"), "branch", "--list")
    assert st.get(f"import_verified:{PRIV}") is None


def test_crm_copy_verdict_exclusions_and_refusals(world, monkeypatch):
    make_crm(world)
    iid, st = run_import(world)
    n = raw(importer.step_import_exclude)(iid, {"gpt": {"exclude": ["prisma/"]}, "claude": {"exclude": []}})
    assert n == 1 and not any(p.startswith("prisma/") for p in importer.candidates(importer.load(iid)))
    assert raw(importer.step_import_start)("импорт CRM из main", 2)["reason"].startswith("Копия CRM уже делается")
    monkeypatch.delenv("GITHUB_TOKEN_CRM_RO")
    st.card_update(iid, status="ошибка")
    r = raw(importer.step_import_start)("импорт CRM из main", 3)
    assert not r["ok"] and "github_token_crm_ro" in r["reason"] and "strong-secrets" in r["reason"]


def test_crm_copy_source_is_named_by_owner_not_main_by_default(world):
    """Дополнение к 2а: источник копии — ветка или коммит, который назвал владелец; без «из …» — подсказка,
    сокращённый SHA — отказ; SHA источника — в данных импорта."""
    make_crm(world)
    st = world.st
    start = raw(importer.step_import_start)
    for text, part in (("импорт CRM", "Укажите, из какой ветки"), ("импорт CRM из abc1234", "полный SHA"),
                       ("импорт CRM из ../x", "не похоже на имя ветки")):
        r = start(text, 1)
        assert not r["ok"] and part in r["reason"], (text, r)
    assert st.get("import_seq") is None                                # отказ — номер не занят
    m = importer.IMPORT_RE.match("импорт CRM в office из work/integration заново")
    assert m.groups() == ("office", "work/integration", " заново")
    head = git("--git-dir", str(world.gh / f"{CRM}.git"), "rev-parse", "work/integration").strip()
    old = git("--git-dir", str(world.gh / f"{CRM}.git"), "rev-list", "--max-parents=0", "main").strip()
    iid, _ = run_import(world, source="work/integration")
    d = importer.load(iid)
    assert d["source"] == "work/integration" and d["crm_sha"] == head and "src/integration.js" in d["entries"]
    st.card_update(iid, status="ошибка")
    r = start(f"импорт CRM из {old.upper()}", 2)                     # коммит, а не ветка
    assert r["ok"] and r["source"] == old
    assert raw(importer.step_import_fetch)(r["iid"])["ok"]
    d = importer.load(r["iid"])
    assert d["crm_sha"] == old and "src/old.js" in d["entries"] and "src/integration.js" not in d["entries"]
    raw(importer.step_import_scan)(r["iid"])
    assert "ключ или токен" in importer.load(r["iid"])["findings"]["src/old.js"]
    st.card_update(r["iid"], status="ошибка")
    r = start("импорт CRM из no-such-branch", 3)
    f = raw(importer.step_import_fetch)(r["iid"])
    assert not f["ok"] and "«no-such-branch»" in f["why"]


def test_crm_copy_blocked_while_code_imports_excluded_modules(world, monkeypatch):
    """Условия GPT §5: выкладка не копируется; код копии, который импортирует исключённые модули (часть другой
    системы, выкладка), — блокер: копия не уходит, пока архитектор не решит; прочие такие импорты — в находки отчёта."""
    from core import memory
    monkeypatch.setattr(memory, "KNOW", world.tmp / "state" / "knowledge")
    make_crm(world, {
        "Procfile": "web: node server.js\n", "docker-compose.prod.yml": "services: {}\n", "Dockerfile": "FROM node\n",
        "deploy/backup.ts": "export const run = 1;\n",
        "src/server.ts": "import { run } from '../deploy/backup';\nimport u from './util.js';\n",
        "src/util.ts": "export default 1;\n",
        "src/sync.js": "// othersys api\n", "src/jobs.js": "const s = require('./sync');\n",
        "src/view.js": "import {\n  c\n} from './client';\n",
        "scripts/deploy-prod.sh": "echo deploy\n",
    })
    iid, st = run_import(world)
    d = importer.load(iid)
    for p in ("Procfile", "docker-compose.prod.yml", "Dockerfile", "deploy/backup.ts"):
        assert d["hard"][p] == importer.DEPLOY, p
    got = {(x["file"], x["target"], x["blocker"]) for x in importer.links(d, importer.candidates(d))}
    assert got == {("src/server.ts", "deploy/backup.ts", True), ("src/jobs.js", "src/sync.js", True),
                   ("src/view.js", "src/client.js", False)}                     # util.js → util.ts — в копии
    text, kind, _ = importer.arch_prompt(iid, "import_review", {})
    assert "src/server.ts (строка 1) → deploy/backup.ts — " + importer.DEPLOY + " — БЛОКЕР" in text
    assert "src/view.js (строка 3) → src/client.js" in text and "scripts/deploy-prod.sh" in text
    assert "БЛОКЕР: импорт исключённого" in text
    text, kind, _ = importer.arch_prompt(iid, "import_verdict", {"round": 1})
    assert kind == "import_verdict" and "src/jobs.js (строка 1) → src/sync.js" in text and "«ДОРАБОТАТЬ»" in text
    # архитекторы «приняли», но блокер есть — копия не уходит
    res = raw(importer.step_import_push)(iid)
    assert not res["ok"] and "блокер до решения архитектора" in res["why"]
    assert "src/server.ts" in res["why"] and "src/jobs.js" in res["why"] and "src/view.js" not in res["why"]
    assert "import" not in git("--git-dir", str(world.gh / f"{PRIV}.git"), "branch", "--list")
    assert st.get(f"import_verified:{PRIV}") is None and not world.api.prs
    # решение архитектора: импортирующие файлы не переносить — копия уходит, импорт данных — в отчёте
    raw(importer.step_import_exclude)(iid, {"claude": {"exclude": ["src/server.ts", "src/jobs.js"]}})
    res = raw(importer.step_import_push)(iid)
    assert res["ok"], res
    files = tree_of(world, "import")
    assert not {"Procfile", "docker-compose.prod.yml", "Dockerfile", "deploy/backup.ts", "src/server.ts"} & set(files)
    assert "src/util.ts" in files and "scripts/deploy-prod.sh" in files                # не жёстко — архитектор оставил
    body = world.api.prs[-1]["body"]
    assert "- Procfile — " + importer.DEPLOY in body and "- deploy/backup.ts — " + importer.DEPLOY in body
    assert "## Найдено сканером: импорт исключённого" in body
    assert "- src/view.js (строка 3) → src/client.js — найдено: ИИН" in body and FAKE_IIN not in body
