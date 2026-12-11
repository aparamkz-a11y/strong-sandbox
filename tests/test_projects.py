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
