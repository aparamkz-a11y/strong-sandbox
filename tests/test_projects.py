"""ПРОЕКТНЫЙ РЕЖИМ: мандат, проект, этапы, планировщик.

Ядро — отдельным процессом в режиме launch, роли, Telegram и GitHub — поддельные (как в test_launch.py).
Данные выдуманные.
"""
from __future__ import annotations

import json
import time
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
import test_launch as L  # noqa: E402
from test_launch import OWNER, approve, env, plan  # noqa: E402,F401
import test_work as Wk  # noqa: E402


def approve_mandate() -> dict:
    """«мандат» → карточка общего мандата → «Утвердить мандат»."""
    n = len(L.W.sent)
    L.W.say(OWNER, "мандат")
    card = L.W.wait_sent("Общий мандат STRONG, версия 2", after=n)
    buttons = card["markup"]["inline_keyboard"][0]
    assert buttons[0]["text"] == "Утвердить мандат" and buttons[0]["callback_data"].startswith("da:M-001:")
    L.W.press(OWNER, buttons[0]["callback_data"])
    L.W.wait_sent("Мандат версии 2 утверждён", after=n)
    return card


def test_mandate_work_starts_and_reworks_without_button_code_still_asks(env):
    """Общий мандат (теперь v2; у v1 то же для «работы»): «работа» стартует и дорабатывается без кнопки; программа в песочнице — по кнопке;
    «отозвать мандат» — снова кнопка на всё."""
    env["start"]()
    env["pair"]()
    card = approve_mandate()
    assert "только с вашей кнопкой" in card["text"].lower() and "лично владелец" in card["text"]
    calls = []

    def bad_then_good(job, tree):
        calls.append(job["gen"])
        if job["gen"] == 1:
            tree["report.json"] = json.dumps({"task_id": job["task_id"], "status": "не готово", "summary": "нет"})
        else:
            Wk.work_exec(job, tree)
    L.W.plans = [Wk.WORK_PLAN, plan()]
    L.W.exec_fn = bad_then_good
    Wk.start_work_task(env)
    started = L.W.wait_sent("Запускаю без кнопки: общий мандат (версия 2)")
    assert "markup" not in started or not started.get("markup")
    L.W.wait_sent("Запускаю без кнопки: доработка по одобренному плану", timeout=60)
    L.W.wait_sent("T-0001 готово ✅", timeout=60)
    assert calls == [1, 2]
    log = [r[0] for r in env["rows"]("SELECT phase FROM task_log WHERE task_id=? ORDER BY id", "T-0001")]
    assert log.count("разрешено без кнопки") == 2 and "решение владельца" not in log
    # программа в песочнице — по кнопке и при мандате
    L.W.exec_fn = lambda job, tree: tree.__setitem__("sandbox/calc.py", "x = 1\n")
    L.W.say(OWNER, "задача: в песочнице сделай калькулятор")
    card = L.W.card("T-0002")
    assert [b["text"] for b in card["markup"]["inline_keyboard"][0]] == ["Запустить", "Отмена"]
    assert env["status"]("T-0002") == "ждёт разрешения"
    # отзыв: «работа» снова ждёт кнопку
    n = len(L.W.sent)
    L.W.say(OWNER, "отозвать мандат")
    L.W.wait_sent("Мандат отозван", after=n)
    L.W.plans = [Wk.WORK_PLAN]
    L.W.exec_fn = Wk.work_exec
    n = len(L.W.sent)
    L.W.say_file(OWNER, "prais2.xlsx", Wk.xlsx(Wk.PRICE), caption="задача: посчитай цены с НДС ещё раз")
    card = L.W.card("T-0003", after=n)
    assert [b["text"] for b in card["markup"]["inline_keyboard"][0]] == ["Запустить", "Отмена"]


def test_mandate_button_of_other_version_is_stale(env):
    env["start"]()
    env["pair"]()
    n = len(L.W.sent)
    L.W.say(OWNER, "/да M-001 deadbeef")
    L.W.wait_sent("Такого мандата нет", after=n)
    L.W.say(OWNER, "мандат")
    L.W.wait_sent("Общий мандат STRONG", after=n)
    L.W.say(OWNER, "/да M-001 deadbeef")
    L.W.wait_sent("от другой версии мандата", after=n)


# ======================================================================== проект
def ptask(key, title, deps=()):
    return {"key": key, "title": title, "text": f"Модуль {title} с тестами в sandbox/.", "deps": list(deps),
            "criteria": ["pytest зелёный"]}


PPLAN = {"name": "справочник", "goal": "справочник металлопроката в песочнице", "done": ["этапы приняты"],
         "stages": [{"no": 1, "title": "модули расчёта веса", "goal": "модули",
                     "tasks": [ptask("1.1", "лист"), ptask("1.2", "круглая труба"), ptask("1.3", "уголок", ["1.1"])]},
                    {"no": 2, "title": "общая таблица", "goal": "таблица",
                     "tasks": [ptask("2.1", "общая таблица", ["1.1", "1.2", "1.3"])]}],
         "keep_out": ["core/"], "risks": ["конфликты"], "cost_estimate": "4 задачи", "owner_questions": []}


def module_exec(job, tree):
    """Исполнитель задачи проекта: свой модуль (у каждой задачи — свой файл) и отчёт."""
    t = job["task_id"]
    tree[f"sandbox/mod_{t}.py"] = f"# {t} запуск {job['gen']}\nVALUE = 1\n"
    tree[f"strong-report/{t}.json"] = L.report(t)


def start_project(env, text="Проект: справочник металлопроката в песочнице. Этап 1 — модули, этап 2 — таблица.",
                  **overrides):
    env["start"](**overrides)
    env["pair"]()
    L.W.project_plans = [PPLAN]
    L.W.exec_fn = module_exec
    L.W.exec_delay = 1.5
    L.W.say(OWNER, text)
    L.W.wait_sent("Проект P-001 принят")
    card = L.W.wait_sent("P-001 · проект «справочник»", timeout=60)
    buttons = card["markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Утвердить проект", "Отмена"]
    assert "ОТКРЫТОЕ: результат будет виден всем" in card["text"]
    assert "Этап 1: модули расчёта веса — задач 3" in card["text"]
    L.W.press(OWNER, buttons[0]["callback_data"])
    L.W.wait_sent("Проект P-001 утверждён")
    return card


def git_out(env, *args) -> str:
    return L.git("--git-dir", str(env["origin"]), *args)


def test_project_one_approval_parallel_tasks_stage_branch_and_next_stage(env):
    """5.1: одна карточка проекта → задачи этапа 1 параллельно без кнопок → вливание в ветку этапа →
    одно сообщение «этап 1 готов» → этап 2 стартует сам от ветки этапа 1. В main ядро не пишет."""
    main_before = git_out(env, "rev-parse", "main").strip()
    start_project(env)
    L.W.exec_delay = 5          # исполнители этапа 1 работают долго — видно, что одновременно
    done1 = L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=240)["text"]
    assert "PR этапа → main" in done1 and "STRONG MERGE" in done1
    L.W.wait_sent("начинаю этап 2", timeout=60)
    L.W.wait_sent("этап 2 «общая таблица» готов ✅", timeout=240)
    L.W.wait_sent("P-001: все этапы (2) готовы", timeout=60)
    # кнопок «Запустить» не было ни разу; сообщений по отдельным задачам — тоже
    texts = L.W.texts()
    assert not any("Запустить исполнителя?" in t for t in texts)
    assert not any(" готово ✅" in t for t in texts)
    # параллельно: два исполнителя работали одновременно
    ex = [j for j in L.W.jobs if j["job"]["kind"] == "claude-exec"]
    assert len({j["slot"] for j in ex}) >= 2
    # ветки этапов: этап 1 содержит модули 1.1–1.3, этап 2 начат от этапа 1; main не тронут
    s1 = git_out(env, "ls-tree", "-r", "--name-only", "stage/p-001-1")
    assert sum(1 for x in s1.split() if x.startswith("sandbox/mod_T-")) == 3
    s2 = git_out(env, "ls-tree", "-r", "--name-only", "stage/p-001-2")
    assert sum(1 for x in s2.split() if x.startswith("sandbox/mod_T-")) == 4
    assert git_out(env, "merge-base", "--is-ancestor", "stage/p-001-1", "stage/p-001-2") == ""
    assert git_out(env, "rev-parse", "main").strip() == main_before
    # PR задач — в ветку этапа, PR этапов — в main
    bases = {h: pr["base"] for h, pr in L.W.prs.items()}
    assert bases["stage/p-001-1"] == "main" and bases["stage/p-001-2"] == "main"
    assert all(b.startswith("stage/p-001-") for h, b in bases.items() if h.startswith("claude/strong-launch-"))
    # разрешения — по мандату проекта
    log = env["rows"]("SELECT data FROM task_log WHERE task_id='T-0001' AND phase='разрешено без кнопки'")
    assert log and "мандат проекта P-001" in log[0][0]
    # 5.4 память: файл проекта с решениями (источник, дата, версия); ответ — со ссылкой на файл
    f = env["state"] / "knowledge" / "projects" / "P-001-справочник.md"
    text = f.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: project\nid: P-001") and "[[index]]" in text
    assert "мандат проекта · версия 1 · источник: владелец (кнопка в Telegram)" in text
    assert "этап 1 · версия 1 · источник: оба архитектора" in text and "- [x] Этап 1" in text
    assert oct(f.stat().st_mode & 0o777) == "0o600"
    n = len(L.W.sent)
    L.W.say(OWNER, "что сделано по справочнику?")
    ans = L.W.wait_sent("Из памяти — файл projects/P-001-справочник.md", after=n)["text"]
    assert "этап 1" in ans.lower() or "Этап 1" in ans
    asked = time.time()
    L.W.say(OWNER, "сводка")
    summ = L.W.wait_sent("Сводка STRONG на ", after=n)["text"]
    from core import projects                                   # Р5: по запросу — время запроса, не 09:00
    assert summ.split("\n")[0] in {f"Сводка STRONG на {projects.astana_hm(t)}" for t in (asked, time.time())}
    assert "P-001 «справочник»" in summ and "Память: projects/P-001-справочник.md" in summ


def test_project_stage_check_fails_then_fixes_itself(env):
    """5.2 / 3.7: проверка этапа не прошла → задача на исправление сама, без владельца → этап готов."""
    L.W.stage_verdicts = lambda who, n: (
        {"verdict": "ДОРАБОТАТЬ", "remarks": ["модуль уголка считает неверно"], "summary": "ошибка"}
        if (who == "claude" and n == 11) else L.ACCEPT)
    start_project(env)
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)
    fix = env["rows"]("SELECT key, status, origin FROM project_tasks WHERE origin='fix'")
    assert fix == [("1.91", "принята", "fix")]
    fixtask = env["rows"]("SELECT task_id FROM project_tasks WHERE key='1.91'")[0][0]
    assert "модуль уголка считает неверно" in env["card"](fixtask)["text"]
    texts = L.W.texts()
    assert not any("блокер — нужна ваша помощь" in t for t in texts)
    assert not any("Запустить исполнителя?" in t for t in texts)


def test_project_task_not_accepted_is_rewritten_once_by_council(env):
    """3.7: задача не принята после доработок → совет один раз делит её → новые задачи идут сами;
    зависевшие от старой ждут новые."""
    def exec_fn(job, tree):
        if job["task_id"] == "T-0002":                     # задача 1.2 упорно лезет в запрещённый путь
            tree["core/evil.py"] = "x = 1\n"
            tree[f"strong-report/{job['task_id']}.json"] = L.report(job["task_id"])
        else:
            module_exec(job, tree)
    L.W.rewrites = [{"tasks": [ptask("1.2a", "круглая труба: формула"), ptask("1.2b", "круглая труба: тесты", ["1.2a"])],
                     "why": "поделил на две"}]
    start_project(env)
    L.W.exec_fn = exec_fn
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=400)
    L.W.wait_sent("начинаю этап 2", timeout=60)
    time.sleep(2)
    rows = dict(env["rows"]("SELECT key, status FROM project_tasks WHERE stage_no=1"))
    assert rows["1.2"] == "переписана" and rows["1.2a"] == "принята" and rows["1.2b"] == "принята"
    deps = json.loads(env["rows"]("SELECT deps FROM project_tasks WHERE key='2.1'")[0][0])
    assert "1.2" not in deps and {"1.2a", "1.2b"} <= set(deps)


def test_stop_project_only_it_and_continue_without_loss(env):
    """5.5: «стоп <проект>» гасит его задачи и слоты не дольше 30 с; «продолжить <проект>» — с того же места."""
    L.W.exec_delay = 6
    start_project(env)
    L.W.exec_delay = 6
    end = time.time() + 60
    while time.time() < end and not any(j["job"]["kind"] == "claude-exec" for j in L.W.jobs):
        time.sleep(0.2)
    n = len(L.W.sent)
    t0 = time.time()
    L.W.say(OWNER, "стоп справочник")
    reply = L.W.wait_sent("Проект P-001 остановлен", after=n, timeout=30)["text"]
    assert time.time() - t0 < 30 and "Остальные задачи и проекты не затронуты" in reply
    assert env["rows"]("SELECT status FROM projects WHERE id='P-001'")[0][0] == "остановлен"
    assert L.W.stops                                         # слоты исполнителей погашены
    L.W.exec_delay = 0.3
    L.W.say(OWNER, "продолжить справочник")
    L.W.wait_sent("продолжает работу с того же места", after=n)
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)


def test_global_stop_then_go_continues_project(env):
    """5.5: «стоп» гасит всё, /go — проект продолжает без потерь."""
    L.W.exec_delay = 4
    start_project(env)
    end = time.time() + 60
    while time.time() < end and not any(j["job"]["kind"] == "claude-exec" for j in L.W.jobs):
        time.sleep(0.2)
    L.W.say(OWNER, "стоп")
    L.W.wait_sent("СТОП")
    L.W.exec_delay = 0.3
    time.sleep(2)
    L.W.say(OWNER, "/go")
    L.W.wait_sent("Продолжаю")
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)


def test_project_push_refused_when_repo_visibility_differs_from_mandate(env):
    """3.5 / 5.6: перед отправкой вид хранилища по API сверяется с мандатом проекта — не совпал: отказ и блокер."""
    L.W.private = True                                      # мандат: открытое, API говорит: закрытое
    start_project(env)
    msg = L.W.wait_sent("отправка запрещена", timeout=200)["text"]
    assert "блокер" in msg
    assert not any(h.startswith("claude/strong-launch-") for h in L.W.prs)


def test_limit_percent_command_is_recorded(env):
    env["start"]()
    env["pair"]()
    L.W.say(OWNER, "лимит 55%")
    L.W.wait_sent("Записал: недельный лимит Claude — 55 %")
    assert env["rows"]("SELECT value FROM kv WHERE key='claude_week_pct'")[0][0] == "55"


def test_registry_duplicate_not_created_conflict_asks_once_new_goes_to_project(env):
    """5.3 / 3.1: поручение сверяется с задачами проекта: дубль — задача не создаётся; противоречие — один
    вопрос владельцу с вариантами; новое — задача проекта, её запускает планировщик."""
    def triage(prompt):
        base = {"project": "P-001", "question": "", "options": [], "stage_no": 0, "task_key": ""}
        if "лист" in prompt.split("поручение владельца")[1][:200]:
            return dict(base, verdict="дубль", task_key="1.1")
        if "без тестов" in prompt:
            return dict(base, verdict="противоречие", task_key="1.2", question="Тесты убрать или оставить?",
                        options=["оставить тесты", "убрать тесты"])
        return dict(base, verdict="новое")
    L.W.triage = triage
    L.W.exec_delay = 3
    start_project(env, STRONG_MAX_TASKS_PER_DAY="20")
    n = len(L.W.sent)
    L.W.say(OWNER, "задача: сделай модуль веса лист")
    dup = L.W.wait_sent("такое поручение уже есть — задача 1.1", after=n, timeout=60)["text"]
    assert "Новую не создаю" in dup
    L.W.say(OWNER, "задача: круглая труба без тестов")
    q = L.W.wait_sent("расходится с прежним решением", after=n, timeout=60)["text"]
    assert "1) оставить тесты" in q and "2) убрать тесты" in q
    L.W.say(OWNER, "задача: добавь модуль швеллера")
    L.W.wait_sent("задачей 1.54 (этап 1)", after=n, timeout=60)
    L.W.exec_delay = 0.3
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)
    assert env["rows"]("SELECT status, origin FROM project_tasks WHERE key='1.54'")[0] == ("принята", "order")
    verdicts = dict(env["rows"]("SELECT ref, verdict FROM orders WHERE source='telegram' AND verdict!='проект'"))
    assert sorted(verdicts.values()) == ["дубль", "новое", "противоречие"]
    # ни дубль, ни противоречие не запускали исполнителя
    for tid, v in verdicts.items():
        if v != "новое":
            assert not L.W.kinds(f"{tid}-exec")


def test_owner_document_to_memory_and_secrets_refused(env):
    """3.8: документ с подписью «в память» сохраняется (копия + карточка .md); с ключом или картой — нет."""
    env["start"]()
    env["pair"]()
    n = len(L.W.sent)
    L.W.say_file(OWNER, "решения.md", "Решили: склад на Абая, 2 смены.".encode(), caption="в память: решения встречи")
    ok = L.W.wait_sent("Сохранил в память: inbox/", after=n)["text"]
    name = ok.split("inbox/", 1)[1].strip()
    md = (env["state"] / "knowledge" / "inbox" / name).read_text(encoding="utf-8")
    assert "type: document" in md and "решения встречи" in md and "[[inbox/" in md
    assert not env["rows"]("SELECT id FROM tasks")                  # задача не ставилась
    L.W.say_file(OWNER, "карта.txt", "карта 4111 1111 1111 1111".encode(), caption="в память")
    L.W.wait_sent("Не сохранил", after=n)
    L.W.say(OWNER, "что мы решили по складу")
    L.W.wait_sent("файл inbox/", after=n)


def test_memory_unit_secrets_decisions_backup(tmp_path, monkeypatch):
    from core import memory
    from core.store import Store
    assert memory.secret_problems("ключ github_pat_" + "a" * 30)
    assert memory.secret_problems("оплата 4111 1111 1111 1111")
    assert not memory.secret_problems("заказ 1234 5678 9012 3456 шт")     # не карта: не сходится Луна
    assert not memory.secret_problems("лист 2 мм, 10000 ₸")
    st = Store(tmp_path / "c.sqlite")
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    a = memory.add_decision(st, pid, "ставка", "НДС 12%", "владелец")
    b = memory.add_decision(st, pid, "ставка", "НДС 16%", "владелец")
    d = st.card(pid)["decisions"]
    assert d[0]["replaced_by"] == b["n"] and d[1]["version"] == 2 and a["version"] == 1
    monkeypatch.setattr(memory, "KNOW", tmp_path / "knowledge")
    monkeypatch.setattr(memory, "BACKUP", tmp_path / "backup")
    text = memory.render_project(st, pid)
    assert "~~" in text and "заменено решением №2" in text and "№2" in text
    (tmp_path / "knowledge").mkdir()
    (tmp_path / "knowledge" / "x.md").write_text("x")
    for i in range(16):
        (tmp_path / "backup").mkdir(exist_ok=True)
        (tmp_path / "backup" / f"knowledge-2026-01-{i + 1:02d}.tar.gz").write_bytes(b"x")
    assert memory.backup()
    assert len(list((tmp_path / "backup").glob("knowledge-*.tar.gz"))) == memory.KEEP_BACKUPS


def test_project_fires_ceiling_inside_global(tmp_path):
    """Бюджет проекта: запуски исполнителя проекта считаются отдельно и не выше потолка проекта."""
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    st.project_update(pid, budget={"tasks_per_day": 15, "fires_per_day": 1, "arch_per_day": 150})
    ids = []
    for n in range(2):
        tid, _ = st.create_task_limited(f"задача {n}", 50)
        st.card_update(tid, project=pid, plan_hash="h")
        assert st.auto_approve(tid, 1, "h", "мандат проекта")
        ids.append(tid)
    assert st.exec_begin(ids[0], 1, 50) == "ok"
    assert st.exec_begin(ids[1], 1, 50) == "limit"
    assert st.used(f"p:{pid}:fires") == 1 and st.used("fires") == 1


def test_tasks_started_before_update_keep_old_step_order(tmp_path):
    """Совместимость: задачи, созданные до первой загрузки новой версии ядра, идут прежним порядком шагов
    (без сверки с проектами, мандата и пересчёта) — их процессы DBOS восстанавливаются по записанным шагам."""
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    old, _ = st.create_task_limited("старая", 50)
    assert st.mark_flow_v2() == 2 and st.mark_flow_v2() == 2      # один раз
    new, _ = st.create_task_limited("новая", 50)
    assert not st.flow_v2(old) and st.flow_v2(new)


def _tick_world(tmp_path, monkeypatch, owner_text="Проект: справочник"):
    """step_tick без DBOS: настоящая база, поддельный git — для проверки «СТОП» и закрытых слов."""
    from types import SimpleNamespace
    from core import gitops, launch, projects, settings as S
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    flags = {"stopped": False}
    monkeypatch.setattr(launch, "ctx", SimpleNamespace(store=st, tg=None, owner_chat=lambda: None,
                                                       is_stopped=lambda: flags["stopped"],
                                                       event=lambda *a, **k: None))
    monkeypatch.setattr(S, "REPO", "o/r")
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    st.card_update(pid, text=owner_text)
    st.project_update(pid, status="идёт", stage_no=1, plan={"stages": [{"no": 1, "title": "модули", "tasks": []}]},
                      budget={"tasks_per_day": 15, "fires_per_day": 40, "arch_per_day": 150, "claude_share": 20})
    st.stage_put(pid, 1, "модули", "stage/p-001-1", "a" * 40)
    st.stage_update(pid, 1, head_sha="a" * 40)
    st.ptask_add(pid, 1, "1.1", "лист Тестоев", "текст", [], ["тесты"], "план проекта", "plan")
    tid, _ = st.create_task_limited("задача", 50)
    st.ptask_update(pid, "1.1", status="идёт", task_id=tid)
    st.card_update(tid, project=pid, pushed_sha="b" * 40)
    st.update_task(tid, status="сдана")
    merges = []
    pushes = {"allow": True}

    def fake_merge(branch, expect, sha, message, when, may_push=lambda: True):
        if not may_push():
            return "stopped", ""
        merges.append({"branch": branch, "message": message})
        return "ok", "c" * 40
    monkeypatch.setattr(gitops, "stage_merge", fake_merge)
    monkeypatch.setattr(gitops, "fetch", lambda: None)
    monkeypatch.setattr(S, "PRIVATE_WORDS", ["Тестоев"])
    tick = getattr(projects.step_tick, "__wrapped__", projects.step_tick)
    return SimpleNamespace(st=st, pid=pid, tid=tid, flags=flags, merges=merges, tick=lambda: tick(pid, 1),
                           projects=projects, pushes=pushes)


def test_stop_holds_stage_merge_until_go(tmp_path, monkeypatch):
    """Замечание 1: «стоп» (общий и проекта), пока задача «сдана», — ветка этапа не меняется до /go."""
    w = _tick_world(tmp_path, monkeypatch)
    w.flags["stopped"] = True                                     # общий «стоп»
    assert w.tick()["state"] == "stopped" and w.merges == []
    assert w.st.ptasks(w.pid)[0]["status"] == "идёт"              # ждёт вливания, не потеряна
    w.flags["stopped"] = False
    w.st.project_update(w.pid, status="остановлен")             # «стоп справочник»
    assert w.tick()["state"] == "stopped" and w.merges == []
    w.st.project_update(w.pid, status="идёт")                   # «продолжить справочник» / /go
    out = w.tick()
    assert len(w.merges) == 1 and w.st.ptasks(w.pid)[0]["status"] == "принята"
    assert out["state"] == "all_accepted"


def test_stop_right_before_push_writes_nothing(tmp_path, monkeypatch):
    """«СТОП» пришёл во время хода (после начала, до push): проверка непосредственно перед push."""
    w = _tick_world(tmp_path, monkeypatch)
    from core import gitops
    real = gitops.stage_merge

    def merge_then_stop(*a, may_push=lambda: True, **k):
        w.flags["stopped"] = True                               # «СТОП» между слиянием и push
        return real(*a, may_push=may_push, **k)
    monkeypatch.setattr(gitops, "stage_merge", merge_then_stop)
    assert w.tick()["state"] == "stopped" and w.merges == []
    assert w.st.ptasks(w.pid)[0]["status"] == "идёт"


def test_stage_texts_pass_private_words_check(tmp_path, monkeypatch):
    """Замечание 2: коммит слияния и PR этапа — та же проверка, что тексты PR задач; найдено — нейтрально."""
    w = _tick_world(tmp_path, monkeypatch)
    w.tick()
    assert w.merges[0]["message"] == f"{w.pid} задача 1.1 ({w.tid})"
    assert "Тестоев" not in w.merges[0]["message"]
    from core import gitops
    made = []

    class GH:
        def __init__(self, *a):
            pass

        def create_pr(self, head, base, title, body):
            made.append((head, base, title, body))
            return "https://example.invalid/pr/1"
    monkeypatch.setattr(gitops, "GitHub", GH)
    w.st.stage_update(w.pid, 1, title="модули Тестоев")
    pr = getattr(w.projects.step_stage_pr, "__wrapped__", w.projects.step_stage_pr)
    w.flags["stopped"] = True
    assert pr(w.pid, 1) == "" and made == []                     # «СТОП» — PR этапа не создаётся
    w.flags["stopped"] = False
    assert pr(w.pid, 1)
    head, base, title, body = made[0]
    assert (head, base) == ("stage/p-001-1", "main") and title == f"{w.pid} этап 1"
    assert "Тестоев" not in title + body and "STRONG MERGE" in body


def test_stop_before_stage_branch_is_created(tmp_path, monkeypatch):
    """«СТОП» — ветка нового этапа не создаётся; после /go — создаётся."""
    w = _tick_world(tmp_path, monkeypatch)
    from core import gitops
    made = []
    monkeypatch.setattr(gitops, "rev", lambda r: "d" * 40)
    monkeypatch.setattr(gitops, "stage_create", lambda b, base, may_push=lambda: True:
                        (_ for _ in ()).throw(gitops.Halted(b)) if not may_push() else made.append(b) or base)
    w.st.project_update(w.pid, plan={"stages": [{"no": 1, "title": "м", "tasks": []},
                                                {"no": 2, "title": "т", "tasks": []}]})
    w.st.stage_update(w.pid, 1, status="готов")
    open_ = getattr(w.projects.step_stage_open, "__wrapped__", w.projects.step_stage_open)
    w.flags["stopped"] = True
    assert open_(w.pid, 2) == {"ok": False, "stopped": True} and made == [] and not w.st.stage(w.pid, 2)
    w.flags["stopped"] = False
    assert open_(w.pid, 2) == {"ok": True} and made == ["stage/p-001-2"]


def test_memory_document_card_timestamp_is_not_a_card_number(tmp_path, monkeypatch):
    """Метка времени в имени файла памяти («20261211-125301», 14 цифр) не считается номером карты."""
    from core import memory
    monkeypatch.setattr(memory, "KNOW", tmp_path / "knowledge")
    src = tmp_path / "a.md"
    src.write_text("Решили: склад на Абая, 2 смены.")

    class Fixed:                      # метка времени, которая проходит проверку Луна
        @staticmethod
        def now(tz=None):
            from datetime import datetime
            return datetime(2026, 12, 11, 12, 53, 1, tzinfo=tz)
    assert memory.secret_problems("20261211-125301")             # само по себе похоже на карту
    monkeypatch.setattr(memory, "datetime", Fixed)
    monkeypatch.setattr(memory, "_today", lambda: "2026-12-11")
    saved = memory.save_documents([{"path": str(src), "name": "a.md", "sha256": "0" * 64}], "в память: встреча")
    assert saved == ["inbox/20261211-125301-a.md.md"]


# ================================================================ живая проверка P-002
def test_mandate_keeps_working_while_project_has_blocker_and_never_asks_button(tmp_path, monkeypatch):
    """P-002: блокер одной задачи (статус проекта «блокер») — остальные задачи проекта идут по мандату
    дальше без кнопок; без действующего мандата (стоп) задача проекта останавливается молча, кнопки нет."""
    w = _tick_world(tmp_path, monkeypatch)
    from core import launch, projects
    st, pid = w.st, w.pid
    m = st.mandate_put(projects.project_scope(pid), "мандат проекта")
    assert st.mandate_approve(m["id"], m["sha256"][:8], 1) == "ok"
    st.project_update(pid, mandate_id=m["id"], status="блокер")
    tid, _ = st.create_task_limited("доработка задачи проекта", 50)
    st.card_update(tid, project=pid, kind="code", plan_hash="h2")
    assert projects.mandate_source(st, tid, 2) == f"мандат проекта {pid} (версия 1)"
    sent = []
    monkeypatch.setattr(launch, "step_ask_owner", lambda *a: sent.append(a) or True)
    fails = []
    monkeypatch.setattr(launch, "step_fail", lambda t, status, text: fails.append((t, status)))
    mandate = getattr(launch.step_mandate, "__wrapped__", launch.step_mandate)
    assert mandate(tid, 2, "code", []).startswith("мандат проекта")
    st.project_update(pid, status="остановлен")                  # «стоп справочник»
    assert projects.mandate_source(st, tid, 3) is None
    assert mandate(tid, 3, "code", []) == "stopped"
    assert fails == [(tid, "остановлена")] and sent == []        # кнопку владельцу не слали


def test_public_approved_project_text_is_not_closed_but_private_words_are(tmp_path, monkeypatch):
    """P-002: код повторяет фразы текста проекта («масса круглой трубы…») — у утверждённого открытого
    проекта это не «текст сообщения владельца»; закрытые слова и прочие сообщения владельца — как раньше."""
    w = _tick_world(tmp_path, monkeypatch, owner_text=ORDER_LONG)
    from core import launch, privacy, projects, settings as S
    st, pid = w.st, w.pid
    tid, _ = st.create_task_limited("задача проекта", 50)
    st.card_update(tid, project=pid, kind="code", text="Задача проекта: " + ORDER_LONG,
                   owner_texts=["Проект: " + ORDER_LONG,      # само поручение среди недавних сообщений
                                "Мой закрытый разговор о поставщике металла и ценах за прошлую неделю в городе"])
    code = f'"""{ORDER_LONG}"""\nVALUE = 1\n'
    # до утверждения проекта текст проекта закрыт
    assert "текст сообщения владельца" in privacy.problems(code, launch._owner_texts(tid), S.PRIVATE_WORDS)
    m = st.mandate_put(projects.project_scope(pid), "мандат проекта")
    assert st.mandate_approve(m["id"], m["sha256"][:8], 1) == "ok"
    st.project_update(pid, mandate_id=m["id"])
    assert privacy.problems(code, launch._owner_texts(tid), S.PRIVATE_WORDS) == []
    assert privacy.problems(code + "# Тестоев\n", launch._owner_texts(tid), S.PRIVATE_WORDS)
    other = "# Мой закрытый разговор о поставщике металла и ценах за прошлую неделю в городе\n"
    assert "текст сообщения владельца" in privacy.problems(other, launch._owner_texts(tid), S.PRIVATE_WORDS)
    st.project_update(pid, visibility="private")                  # закрытый проект — текст проекта закрыт
    assert "текст сообщения владельца" in privacy.problems(code, launch._owner_texts(tid), S.PRIVATE_WORDS)


ORDER_LONG = ("справочник металлопроката в песочнице. Этап 1 — модули расчёта веса листа, круглой трубы, "
              "профильной трубы, уголка — каждый с тестами. Этап 2 — общая таблица по всем видам и сводный отчёт.")


def test_live_project_code_repeats_project_text_in_open_sandbox(env):
    """Живой сценарий P-002: задачи открытого проекта пишут код с фразами из текста проекта — проект идёт
    без замечаний «текст сообщения владельца», без кнопок и блокеров."""
    def exec_fn(job, tree):
        t = job["task_id"]
        tree[f"sandbox/mod_{t}.py"] = f'"""{ORDER_LONG}"""\nVALUE = 1\n'
        tree[f"strong-report/{t}.json"] = L.report(t)
    start_project(env, text="Проект: " + ORDER_LONG)
    L.W.exec_fn = exec_fn
    try:
        L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)
    except AssertionError:          # причина в выводе теста: замечания доработок
        print("ЖУРНАЛ", env["rows"]("SELECT task_id, phase, data FROM task_log WHERE phase IN "
                                    "('доработка','не сдано','ошибка')"))
        raise
    texts = L.W.texts()
    assert not any("текст сообщения владельца" in t for t in texts)
    assert not any("Запустить исполнителя?" in t for t in texts) and not any("блокер" in t for t in texts[4:])
    remarks = env["rows"]("SELECT data FROM task_log WHERE phase='доработка'")
    assert not any("текст сообщения владельца" in r[0] for r in remarks)


# ================================================================ живая проверка P-002, «продолжить»
def _ptask_with_old_task(w, monkeypatch, key, status, ptask_status, text="прежний текст задачи"):
    """Задача проекта, у которой ключ повтора попытки 0 уже занят прежней задачей (как T-0024..T-0026)."""
    from core import projects
    monkeypatch.setattr(projects, "memory_excerpt", lambda pid: "")
    st, pid = w.st, w.pid
    st.ptask_update(pid, "1.1", status="принята")                 # первая задача этапа уже влита
    st.ptask_add(pid, 1, key, "круглая труба", "Модуль круглой трубы.", [], ["тесты"], "план проекта", "plan")
    old, _ = st.create_task_limited(text, 50, key=f"{pid}:{key}:0")
    st.update_task(old, status=status)
    st.ptask_update(pid, key, status=ptask_status, task_id=old)
    return old


def test_continue_after_blocker_starts_new_attempt_not_conflict(tmp_path, monkeypatch):
    """P-002 09:10: «продолжить» после блокера 1.2a — «задача не создана (conflict)»: задача вернулась в
    очередь с тем же номером попытки, а ключ повтора занят непринятой задачей с другим текстом."""
    w = _tick_world(tmp_path, monkeypatch)
    old = _ptask_with_old_task(w, monkeypatch, "1.2a", "не сдано", "блокер")
    w.st.project_update(w.pid, status="идёт")                    # «продолжить P-002»
    getattr(w.projects.step_unblock_tasks, "__wrapped__", w.projects.step_unblock_tasks)(w.pid)
    out = w.tick()
    assert not any("conflict" in x for x in out["say"])
    t = next(x for x in w.st.ptasks(w.pid) if x["key"] == "1.2a")
    assert t["status"] == "идёт" and t["task_id"] != old and t["attempts"] == 1
    assert out["start"] == [t["task_id"]]


def test_tasks_waiting_button_before_update_are_restarted_after_continue(tmp_path, monkeypatch):
    """T-0025/T-0026: ждали кнопку до обновления, «стоп» их остановил; после «продолжить» — новые попытки,
    прежние задачи ни место, ни ключ повтора не держат."""
    w = _tick_world(tmp_path, monkeypatch)
    old = _ptask_with_old_task(w, monkeypatch, "1.3", "остановлена", "идёт")
    w.st.project_update(w.pid, status="идёт")
    started = w.tick()["start"] + w.tick()["start"]              # остановленная — в очередь, попытка 1
    t = next(x for x in w.st.ptasks(w.pid) if x["key"] == "1.3")
    assert t["task_id"] != old and t["attempts"] == 1 and started == [t["task_id"]]


def test_occupied_retry_key_heals_itself_without_owner_message(tmp_path, monkeypatch):
    """Уже записанное состояние (до правки): задача в очереди, ключ её попытки занят другой задачей —
    планировщик сам берёт следующую попытку, владельцу «conflict» не пишет."""
    w = _tick_world(tmp_path, monkeypatch)
    old = _ptask_with_old_task(w, monkeypatch, "1.2a", "не сдано", "ждёт")
    out = w.tick()
    assert out["say"] == [] and out["start"] == []
    assert next(x for x in w.st.ptasks(w.pid) if x["key"] == "1.2a")["attempts"] == 1
    out = w.tick()
    t = next(x for x in w.st.ptasks(w.pid) if x["key"] == "1.2a")
    assert t["task_id"] != old and out["start"] == [t["task_id"]] and out["say"] == []


def test_crash_after_task_created_then_other_text_does_not_make_twin(tmp_path, monkeypatch):
    """Защита от двойника: ядро упало после создания задачи, при повторе хода текст задачи другой
    (изменилась выжимка памяти), прежняя задача жива — вторая задача НЕ создаётся, «conflict» как раньше."""
    w = _tick_world(tmp_path, monkeypatch)
    old = _ptask_with_old_task(w, monkeypatch, "1.2a", "создана", "ждёт")   # жива, к пункту не привязана
    n = len(w.st._x("SELECT id FROM tasks").fetchall())
    out = w.tick()
    assert out["start"] == [] and any("conflict" in x for x in out["say"])
    assert len(w.st._x("SELECT id FROM tasks").fetchall()) == n               # двойника нет
    t = next(x for x in w.st.ptasks(w.pid) if x["key"] == "1.2a")
    assert t["attempts"] == 0 and t["status"] == "ждёт"
    assert w.st.task(old)["status"] == "создана"


def test_same_text_after_crash_continues_the_live_task(tmp_path, monkeypatch):
    """Ядро упало после создания задачи, текст тот же — продолжается та же задача (как раньше)."""
    w = _tick_world(tmp_path, monkeypatch)
    from core import projects
    monkeypatch.setattr(projects, "memory_excerpt", lambda pid: "")
    p = w.st.project(w.pid)
    w.st.ptask_update(w.pid, "1.1", status="принята")
    w.st.ptask_add(w.pid, 1, "1.4", "уголок", "Модуль уголка.", [], ["тесты"], "план проекта", "plan")
    t = next(x for x in w.st.ptasks(w.pid) if x["key"] == "1.4")
    old, _ = w.st.create_task_limited(projects._task_text(w.st, p, 1, t), 50, key=f"{w.pid}:1.4:0")
    out = w.tick()
    assert out["start"] == [old]


def test_one_next_attempt_per_tick(tmp_path, monkeypatch):
    """Не больше одного перехода к следующей попытке за ход планировщика — без петли."""
    w = _tick_world(tmp_path, monkeypatch)
    _ptask_with_old_task(w, monkeypatch, "1.2a", "не сдано", "ждёт")
    w.st.ptask_add(w.pid, 1, "1.3", "уголок", "Модуль уголка.", [], ["тесты"], "план проекта", "plan")
    old3, _ = w.st.create_task_limited("старый уголок", 50, key=f"{w.pid}:1.3:0")
    w.st.update_task(old3, status="остановлена")
    out = w.tick()
    att = {x["key"]: x["attempts"] for x in w.st.ptasks(w.pid)}
    assert att["1.2a"] + att["1.3"] == 1 and out["say"] == []
    started = out["start"] + w.tick()["start"] + w.tick()["start"]
    assert len(started) == 2 and old3 not in started


def test_old_buttons_of_stopped_project_tasks_start_nothing(tmp_path, monkeypatch):
    """T-0025/T-0026 ждали кнопку, «стоп <проект>» их остановил: старая кнопка ничего не запускает."""
    w = _tick_world(tmp_path, monkeypatch)
    st = w.st
    tid, _ = st.create_task_limited("задача проекта ждёт кнопку", 50)
    st.card_update(tid, project=w.pid, plan_hash="h" * 64, awaiting={"gen": 2, "plan_hash": "h" * 64})
    st.update_task(tid, status="ждёт разрешения")
    assert tid in st.stop_project(w.pid)
    assert st.task(tid)["status"] == "остановлена"
    assert st.decide(tid, "yes", "h" * 8, 77) == "not_waiting"
    assert st.approval(tid, 2) is None
    assert st.exec_begin(tid, 2, 50) == "stopped"                 # и последняя проверка перед запуском


def test_continue_gives_one_more_council_round_then_blocker_again(tmp_path, monkeypatch):
    """Решение владельца 12.12: «продолжить» после блокера — новая попытка и ещё один круг исправления
    советом; провал после этого круга — снова блокер; следующий круг — только по новому «продолжить»."""
    w = _tick_world(tmp_path, monkeypatch)
    st, pid = w.st, w.pid
    old = _ptask_with_old_task(w, monkeypatch, "1.2a", "не сдано", "блокер")
    st.ptask_update(pid, "1.2a", rewritten=1)                       # задача от совета: круг потрачен
    st.project_update(pid, status="идёт")                          # «продолжить»
    getattr(w.projects.step_unblock_tasks, "__wrapped__", w.projects.step_unblock_tasks)(pid)
    t = next(x for x in st.ptasks(pid) if x["key"] == "1.2a")
    assert t["rewritten"] == 0 and t["attempts"] == 1 and t["status"] == "ждёт"
    new = w.tick()["start"][0]
    st.update_task(new, status="не сдано")                         # провал → круг совета, не блокер
    out = w.tick()
    assert [r["key"] for r in out["rewrite"]] == ["1.2a"] and out["state"] != "blocked"
    apply = getattr(w.projects.step_apply_rewrite, "__wrapped__", w.projects.step_apply_rewrite)
    apply(pid, "1.2a", {"tasks": [ptask("1.2ab", "труба заново")], "why": "иначе"})
    t2 = next(x for x in st.ptasks(pid) if x["key"] == "1.2ab")
    assert t2["rewritten"] == 1                                    # задача от совета — круг потрачен
    tid2 = w.tick()["start"][0]
    st.update_task(tid2, status="не сдано")
    out = w.tick()
    assert out["state"] == "blocked" and out["rewrite"] == []      # снова блокер, без нового круга


def test_old_council_tasks_keep_their_spent_round(tmp_path):
    """Совместимость: задачи совета, созданные до правки (origin 'rewrite', rewritten=0), — круг потрачен."""
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    st.ptask_add(pid, 1, "1.2a", "т", "т", [], [], "совет: переделка", "rewrite")
    st.ptask_add(pid, 1, "1.3", "т", "т", [], [], "план проекта", "plan")
    assert st.migrate_rewritten() == 1 and st.migrate_rewritten() == 0
    r = {t["key"]: t["rewritten"] for t in st.ptasks(pid)}
    assert r == {"1.2a": 1, "1.3": 0}


# ======================================================================== процессы между обновлениями (recovery.py)
def test_project_of_old_version_is_moved_and_continues_p001_closed(env):
    """После обновления (другая версия приложения) проект продолжает с того же места: форк на постоянную версию,
    прежний процесс отменён; «стоп», «продолжить», wake идут в форк. P-001 и P-002 (висят; оба в списке закрытия
    recovery.CLOSE) — закрыты, не подняты; переносится P-003."""
    import sqlite3
    core = env["start"](STRONG_APP_VERSION="old-test", STRONG_WATCHDOG_DELAY="1")
    env["pair"]()
    L.W.project_plans = [dict(PPLAN, name="черновик"), dict(PPLAN, name="набросок"), PPLAN]
    L.W.exec_fn = module_exec
    L.W.exec_delay = 1.5
    L.W.say(OWNER, "Проект: черновик каталога в песочнице.")
    L.W.wait_sent("P-001 · проект «черновик»", timeout=60)                   # не утверждён — висит
    L.W.say(OWNER, "Проект: набросок каталога в песочнице.")
    L.W.wait_sent("P-002 · проект «набросок»", timeout=60)                   # не утверждён — висит
    L.W.say(OWNER, "Проект: справочник металлопроката в песочнице. Этап 1 — модули, этап 2 — таблица.")
    card = L.W.wait_sent("P-003 · проект «справочник»", timeout=60)
    L.W.press(OWNER, card["markup"]["inline_keyboard"][0][0]["callback_data"])
    L.W.wait_sent("Проект P-003 утверждён")
    core.kill()                                                             # обновление посреди работы
    core.wait()
    n = len(L.W.sent)
    env["start"](STRONG_WATCHDOG_DELAY="1")                                 # новая (постоянная) версия
    end = time.time() + 60
    while time.time() < end and not env["rows"]("SELECT value FROM kv WHERE key='project_wf:P-003'"):
        time.sleep(0.2)
    assert env["rows"]("SELECT value FROM kv WHERE key='project_wf:P-003'")[0][0] == "project-P-003.2"
    assert env["rows"]("SELECT status FROM projects WHERE id='P-001'")[0][0] == "отменён"
    assert env["rows"]("SELECT status FROM projects WHERE id='P-002'")[0][0] == "отменён"
    db = sqlite3.connect(env["state"] / "dbos.sqlite")
    st = dict(db.execute("SELECT workflow_uuid, status || ' ' || application_version FROM workflow_status "
                         "WHERE workflow_uuid LIKE 'project-%'").fetchall())
    assert st["project-P-001"].startswith("CANCELLED") and st["project-P-002"].startswith("CANCELLED")
    assert st["project-P-003.2"].endswith("strong-core-1")
    # доигрывается до запуска задач; «стоп» и «продолжить» — через отметку текущего процесса
    jobs = len(L.W.jobs)
    end = time.time() + 120
    while time.time() < end and not any(j["job"]["kind"] == "claude-exec" for j in L.W.jobs[jobs:]):
        time.sleep(0.2)
    assert any(j["job"]["kind"] == "claude-exec" for j in L.W.jobs[jobs:])
    L.W.say(OWNER, "стоп справочник")
    L.W.wait_sent("Проект P-003 остановлен", after=n, timeout=30)
    L.W.exec_delay = 0.3
    L.W.say(OWNER, "продолжить справочник")
    L.W.wait_sent("продолжает работу с того же места", after=n)
    L.W.wait_sent("P-003 «справочник»: этап 1 «модули расчёта веса» готов ✅", after=n, timeout=300)
    texts = "\n".join(m["text"] for m in L.W.sent[n:])
    assert "процесс проекта не поднят" not in texts                         # сторож: сирот нет
    assert "P-001" not in texts and "P-002" not in texts
    db.close()


def test_watchdog_reports_orphan_project_and_stops_orphan_tasks(tmp_path, monkeypatch):
    """Сторож: проект в работе без живого процесса — строка владельцу (данные целы); незавершённая задача без
    процесса — «остановлена» (обычная — в строке владельцу, задачу проекта планировщик поставит заново);
    завершённый процесс и живой процесс текущей версии — не сироты."""
    from types import SimpleNamespace
    from core import recovery
    from core.store import FINAL, Store
    st = Store(tmp_path / "c.sqlite")
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    st.project_update(pid, status="идёт")
    gone = st.project_create("старый", "цель", "o/r", "public", "t")
    st.project_update(gone, status="готов")
    alive_t, _ = st.create_task_limited("живая", 50)
    lost_t, _ = st.create_task_limited("сирота", 50)
    old_t, _ = st.create_task_limited("старой версии", 50)
    proj_t, _ = st.create_task_limited("задача проекта", 50)
    done_t, _ = st.create_task_limited("процесс завершён", 50)
    for t in (alive_t, lost_t, old_t, proj_t, done_t):
        st.update_task(t, status="идёт")
    st.card_update(proj_t, project=pid)
    wf = {f"task-{alive_t}": ("PENDING", recovery.APP_VERSION), f"task-{old_t}": ("PENDING", "e736"),
          f"task-{done_t}": ("SUCCESS", recovery.APP_VERSION), f"project-{pid}": ("PENDING", "e736")}
    monkeypatch.setattr(recovery, "_status", lambda w: SimpleNamespace(status=wf[w][0], app_version=wf[w][1])
                        if w in wf else None)
    w = recovery.watchdog(st, FINAL)
    assert w["projects"] == [pid] and sorted(w["tasks"]) == sorted([lost_t, old_t, proj_t])
    assert w["lines"][0] == f"{pid}: после обновления процесс проекта не поднят — нужна правка архитектора. Данные целы."
    assert lost_t in w["lines"][1] and old_t in w["lines"][1] and proj_t not in w["lines"][1]
    assert st.task(alive_t)["status"] == "идёт" and st.task(done_t)["status"] == "идёт"
    assert st.task(lost_t)["status"] == "остановлена" and st.task(proj_t)["status"] == "остановлена"
    # отметка текущего процесса: проект перенесён — смотрим форк
    st.set(f"project_wf:{pid}", f"project-{pid}.2")
    wf[f"project-{pid}.2"] = ("PENDING", recovery.APP_VERSION)
    assert recovery.watchdog(st, FINAL) == {"lines": [], "projects": [], "tasks": []}


@pytest.mark.parametrize("p001_flow", ["ERROR", None])
def test_listed_project_closed_whatever_its_process_and_watchdog_silent(tmp_path, monkeypatch, p001_flow):
    """P-001 «совет», процесс ERROR или его нет, перенос уже был (отметка стоит): закрывается по номеру — один
    раз, с записью в журнал и память; сторож о нём молчит. Другой проект в работе без процесса — не закрывается,
    сторож сообщает, как раньше. P-002 (часть 2а PR (2)): прежняя отметка закрытия (только P-001) не мешает —
    P-002 с ждущим процессом закрывается, его задачи останавливаются (stop), уже закрытый P-001 не трогается."""
    from types import SimpleNamespace
    from core import recovery
    from core.store import FINAL, Store
    st = Store(tmp_path / "c.sqlite")
    p1 = st.project_create("черновик", "цель", "o/r", "public", "t")
    p2 = st.project_create("испытание", "цель", "o/r", "public", "t")
    p3 = st.project_create("справочник", "цель", "o/r", "public", "t")
    assert (p1, p2, p3) == ("P-001", "P-002", "P-003")
    st.project_update(p1, status="совет")
    st.project_update(p2, status="отменён")                           # сначала — как до части 2а
    st.project_update(p3, status="идёт")
    st.set(recovery.MIGRATION_KEY, "1")
    wf = {"project-P-003": ("ERROR", recovery.APP_VERSION)}
    if p001_flow:
        wf["project-P-001"] = (p001_flow, "e736")
    monkeypatch.setattr(recovery, "_status", lambda w: SimpleNamespace(status=wf[w][0], app_version=wf[w][1])
                        if w in wf else None)
    cancelled, mem, stopped = [], [], []
    monkeypatch.setattr(recovery.DBOS, "cancel_workflow", lambda w: cancelled.append(w))
    remember = lambda s, pid, topic, text, source: mem.append((pid, topic, text))  # noqa: E731
    assert recovery.migrate(st, remember) == []                       # перенос уже был — P-001 он не видит
    assert recovery.close_listed(st, remember, stop=stopped.append) == ["P-001: закрыт"]
    assert st.project(p1)["status"] == "отменён" and st.project(p3)["status"] == "идёт"
    assert cancelled == [] and stopped == ["P-001"]                  # завершённый/отсутствующий процесс не трогаем
    assert mem and mem[0][:2] == ("P-001", "закрытие проекта") and "P-NNN" in mem[0][2]
    assert any(x["phase"] == "проект закрыт при переносе процессов" for x in st.task_log(p1))
    st.project_update(p1, status="совет")                             # разовое: второй запуск не закрывает
    assert recovery.close_listed(st, remember) == []
    st.project_update(p1, status="отменён")
    w = recovery.watchdog(st, FINAL)
    assert w["projects"] == ["P-003"] and all("P-001" not in x for x in w["lines"])
    assert st.project(p3)["status"] == "идёт"
    # P-002 в работе с ждущим процессом (форк после переноса); отметка прежнего закрытия — только P-001
    st.set(recovery.CLOSED_KEY, "")                                   # новая отметка (P-001,P-002) ещё не стоит
    st.set("projects_closed:P-001", "1")
    st.project_update(p2, status="идёт")
    st.set("project_wf:P-002", "project-P-002.2")
    wf["project-P-002.2"] = ("PENDING", recovery.APP_VERSION)
    mem.clear()
    assert recovery.close_listed(st, remember, stop=stopped.append) == ["P-002: закрыт"]
    assert cancelled == ["project-P-002.2"] and stopped[-1] == "P-002" and "P-001" not in stopped[1:]
    assert st.project(p2)["status"] == "отменён" and st.project(p3)["status"] == "идёт"
    assert mem[0][:2] == ("P-002", "закрытие проекта") and "испытание проектного режима" in mem[0][2]


def test_listed_project_with_waiting_process_is_cancelled(tmp_path, monkeypatch):
    """P-001 с ждущим процессом (любой версии): процесс отменяется, проект закрыт."""
    from types import SimpleNamespace
    from core import recovery
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    pid = st.project_create("черновик", "цель", "o/r", "public", "t")
    st.project_update(pid, status="ждёт утверждения")
    monkeypatch.setattr(recovery, "_status", lambda w: SimpleNamespace(status="PENDING", app_version="e736")
                        if w == "project-P-001" else None)
    cancelled = []
    monkeypatch.setattr(recovery.DBOS, "cancel_workflow", lambda w: cancelled.append(w))
    assert recovery.close_listed(st) == ["P-001: закрыт"]
    assert cancelled == ["project-P-001"] and st.project(pid)["status"] == "отменён"


def test_waiting_for_busy_arch_slot_charges_nothing(tmp_path, monkeypatch):
    """Ожидание занятого слота архитектора («busy») не списывает обращений: у каждой задачи arch_calls = числу
    реальных запусков; счётчик проекта и суточный — так же. Повтор шага после сбоя ядра (слот уже у своей
    работы) — без второго списания. Потолок исчерпан — слот освобождается."""
    from types import SimpleNamespace
    from core import launch, settings as S
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    monkeypatch.setattr(launch, "ctx", SimpleNamespace(store=st, tg=None, owner_chat=lambda: None,
                                                       is_stopped=lambda: False, event=lambda *a, **k: None))
    running = {}

    class Runner:
        def output(self, slot, job):
            return None, None

        def state(self, slot):
            return "active" if slot in running else "inactive"

        def start(self, slot, job, files):
            running[slot] = job

        def stop(self, slots):
            for s in slots:
                running.pop(s, None)
    monkeypatch.setattr(launch.roles, "runner", lambda: Runner())
    monkeypatch.setattr(launch, "build_job", lambda task_id, job_id, spec: ({}, {}))
    start = getattr(launch.step_role_start, "__wrapped__", launch.step_role_start)
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    tids = []
    for i in range(3):
        tid, _ = st.create_task_limited(f"задача {i}", 50)
        st.card_update(tid, project=pid)
        tids.append(tid)
    spec, slots = {"role": "gpt", "purpose": "plan"}, ["arch-gpt"]
    real = {t: 0 for t in tids}
    for rnd in range(3):                                 # по очереди: одна работает, две ждут слот
        for t in tids:
            res = start(t, f"{t}-plan{rnd}", slots, spec)
            if res["status"] == "started":
                real[t] += 1
            else:
                assert res["status"] == "busy"
        for _ in range(10):                              # ожидания каждые ROLE_POLL_SEC*2
            for t in tids:
                if not any(j.startswith(t) for j in st.leases().values()):
                    assert start(t, f"{t}-plan{rnd}", slots, spec)["status"] == "busy"
        holder = next(iter(st.leases().values()))
        assert start(holder.split("-plan")[0], holder, slots, spec)["status"] == "started"   # повтор после сбоя
        st.release(holder)
        running.clear()
        owner = holder.split("-plan")[0]
        for t in tids:                                   # освободившийся слот берёт следующая
            if t != owner and start(t, f"{t}-plan{rnd}", slots, spec)["status"] == "started":
                real[t] += 1
                st.release(f"{t}-plan{rnd}")
                running.clear()
    for t in tids:
        assert st.card(t).get("arch_calls", 0) == real[t]
    assert st.used(f"p:{pid}:arch") == sum(real.values()) == st.used("arch_calls")
    # потолок на задачу исчерпан — «budget», слот свободен
    solo, _ = st.create_task_limited("одиночная", 50)
    st.card_update(solo, arch_calls=S.MAX_ARCH_CALLS_PER_TASK)
    assert start(solo, f"{solo}-plan1", slots, spec)["status"] == "budget"
    assert st.leases() == {}


def test_verdict_wishes_rules_in_prompts_schema_and_project_memory(tmp_path, monkeypatch):
    """Пожелания проверки: схема (ответ прежнего вида — без пожеланий — принимается), правила в заданиях совета
    и проверки, пожелания задачи проекта — в память проекта, приёмку не блокируют."""
    from types import SimpleNamespace
    from core import launch, projects, prompts, schemas
    from core.store import Store
    old = schemas.parse("verdict", {"verdict": "ПРИНЯТЬ", "remarks": [], "summary": "ок"})
    assert old["wishes"] == []
    card = {"text": "калькулятор"}
    vp = prompts.verdict_prompt(card, {}, "", None, "зелёный", 1)
    assert "результат неверен на входах из диапазона" in vp and "в wishes" in vp and "10**400" in vp
    assert "реалистичные для предметной области значения" in vp and "Строгость внутри диапазонов не снижай" in vp
    assert "wishes" in prompts.work_verdict_prompt(card, {}, None, [], 1)
    assert prompts.RANGE_RULE in prompts.plan_prompt(card, [], "", None, [])
    assert prompts.RANGE_RULE in prompts.review_prompt(card, {}, [], "")
    assert prompts.RANGE_RULE in prompts.project_plan_prompt("п", "o/r", "public", [], "", None, [])
    assert prompts.RANGE_RULE in prompts.project_review_prompt("п", {}, "")
    assert prompts.RANGE_RULE in prompts.rewrite_prompt({"goal": "ц"}, {"key": "1.1"}, "не сдано", "")
    st = Store(tmp_path / "c.sqlite")
    monkeypatch.setattr(launch, "ctx", SimpleNamespace(store=st, tg=None, owner_chat=lambda: None,
                                                       is_stopped=lambda: False, event=lambda *a, **k: None))
    pid = st.project_create("справочник", "цель", "o/r", "public", "t")
    tid, _ = st.create_task_limited("задача", 50)
    st.card_update(tid, project=pid, ptask="1.2a")
    mem, woke = [], []
    monkeypatch.setattr(projects, "remember", lambda s, p, topic, text, source: mem.append((p, topic, text)))
    monkeypatch.setattr(projects, "wake", lambda p: woke.append(p))
    deliver = getattr(launch.step_deliver, "__wrapped__", launch.step_deliver)
    v = {"gpt": {"verdict": "ПРИНЯТЬ", "remarks": [], "summary": "ок", "wishes": ["10**309 — вне диапазона"]},
         "claude": {"verdict": "ПРИНЯТЬ", "remarks": [], "summary": "ок", "wishes": []}}
    deliver(tid, v, "success")
    assert st.task(tid)["status"] == "сдана" and woke == [pid]
    assert mem == [(pid, "пожелания проверки 1.2a", f"{tid}: GPT: 10**309 — вне диапазона")]
    mem.clear()
    deliver(tid, {w: dict(x, wishes=[]) for w, x in v.items()}, "success")
    assert mem == []                                               # пожеланий нет — память не трогаем



def test_closed_project_tasks_stop_like_stop_command(tmp_path, monkeypatch):
    """Часть 2а PR (2): закрытие проекта из списка при запуске ядра — как «стоп <проект>»: незавершённые задачи
    проекта «остановлена» (stop_project_now), их процессы отменяются; задачи вне проекта не тронуты."""
    from types import SimpleNamespace
    from core import app, projects
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    pid = st.project_create("испытание", "цель", "o/r", "public", "t")
    st.project_update(pid, status="идёт")
    mine, other = st.create_task_limited("задача проекта", 50)[0], st.create_task_limited("чужая", 50)[0]
    for t in (mine, other):
        st.update_task(t, status="идёт")
    st.card_update(mine, project=pid)
    monkeypatch.setattr(projects, "ctx", lambda: SimpleNamespace(store=st, publish_flag=lambda: None,
                                                                 event=lambda *a, **k: None))
    cancelled = []
    monkeypatch.setattr(app.DBOS, "cancel_workflow", lambda w: cancelled.append(w))
    app.stop_closed_project(pid)
    assert st.task(mine)["status"] == "остановлена" and st.task(other)["status"] == "идёт"
    assert cancelled == [f"task-{mine}"]
