"""ПРОЕКТНЫЙ РЕЖИМ: мандат, проект, этапы, планировщик.

Ядро — отдельным процессом в режиме launch, роли, Telegram и GitHub — поддельные (как в test_launch.py).
Данные выдуманные.
"""
from __future__ import annotations

import json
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
    card = L.W.wait_sent("Общий мандат STRONG, версия 1", after=n)
    buttons = card["markup"]["inline_keyboard"][0]
    assert buttons[0]["text"] == "Утвердить мандат" and buttons[0]["callback_data"].startswith("da:M-001:")
    L.W.press(OWNER, buttons[0]["callback_data"])
    L.W.wait_sent("Мандат версии 1 утверждён", after=n)
    return card


def test_mandate_work_starts_and_reworks_without_button_code_still_asks(env):
    """Общий мандат v1: «работа» стартует и дорабатывается без кнопки; программа в песочнице — по кнопке;
    «отозвать мандат» — снова кнопка на всё."""
    env["start"]()
    env["pair"]()
    card = approve_mandate()
    assert "только с вашей кнопкой" in card["text"] and "лично владелец" in card["text"]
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
    started = L.W.wait_sent("Запускаю без кнопки: общий мандат (версия 1)")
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


def start_project(env, text="Проект: справочник металлопроката в песочнице. Этап 1 — модули, этап 2 — таблица."):
    env["start"]()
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
