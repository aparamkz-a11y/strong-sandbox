"""Файл владельца попадает в задачу только с явной связью (решение владельца 12.12, ответы архитектора):
подпись к файлу; ответ на сообщение с файлом или на сообщение бота «Файл получен»; «Да — все» на вопрос
«Взять файл … в эту задачу?» (до 10 минут, задача ждёт). К задачам проекта файлы не прикрепляются."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import test_launch as L  # noqa: E402
from test_launch import OWNER, env  # noqa: E402,F401


def files(env) -> dict:
    return dict(env["rows"]("SELECT name, task_id FROM files"))


def wait_files(env, pred, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        f = files(env)
        if pred(f):
            return f
        time.sleep(0.2)
    raise AssertionError(f"файлы: {files(env)}")


def started(env, **kw):
    env["start"](**kw)
    env["pair"]()


def test_unrelated_task_does_not_take_file_no_keeps_it_for_next(env):
    """Файл + задача отдельным сообщением без связи → вопрос со списком и «Да — все»/«Нет» (2-А); «Нет» →
    задача без файла, файл ждёт и предлагается к следующей задаче (4-А)."""
    started(env)
    L.W.say_file(OWNER, "prais.xlsx", b"PK-fake")
    L.W.wait_sent("Файл получен")
    L.W.say(OWNER, "задача: сделай калькулятор веса листа")
    q = L.W.wait_sent("T-0001: взять файл «prais.xlsx» в эту задачу?")
    buttons = q["markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Да — все", "Нет"]
    assert files(env) == {"prais.xlsx": None}                     # сам не прикрепился
    assert not L.W.kinds("T-0001-plan")                           # совет ждёт ответа: план — на полном входе
    L.W.press(OWNER, buttons[1]["callback_data"])
    L.W.wait_sent("Хорошо, задача T-0001 — без файла")
    L.W.wait_sent("T-0001 · план готов", timeout=60)
    assert files(env) == {"prais.xlsx": None}
    L.W.say(OWNER, "задача: сделай калькулятор веса трубы")
    L.W.wait_sent("T-0002: взять файл «prais.xlsx» в эту задачу?")


def test_caption_links_file_to_task(env):
    """(а) Файл с подписью-задачей в одном сообщении — прикреплён, вопроса нет."""
    started(env)
    L.W.say_file(OWNER, "prais.xlsx", b"PK-fake", caption="задача: посчитай цены с НДС")
    wait_files(env, lambda f: f.get("prais.xlsx") == "T-0001")
    L.W.wait_sent("T-0001: план", timeout=60)       # совет начал сразу (вид плана здесь не важен)
    assert not any("в эту задачу?" in t for t in L.W.texts())


def test_reply_to_file_message_or_bot_receipt_links_file(env):
    """(б) Ответ на сообщение владельца с файлом — прикреплён; ответ на сообщение бота «Файл получен» — тоже (3-Б)."""
    started(env)
    up1 = L.W.say_file(OWNER, "a.xlsx", b"PK-a")
    L.W.wait_sent("Файл получен: a.xlsx")
    L.W.say(OWNER, "задача: посчитай цены с НДС", reply_to=up1)          # ответ на своё сообщение с файлом
    wait_files(env, lambda f: f.get("a.xlsx") == "T-0001")
    n = len(L.W.sent)
    L.W.say_file(OWNER, "b.xlsx", b"PK-b")
    ack = L.W.wait_sent("Файл получен: b.xlsx", after=n)
    L.W.say(OWNER, "задача: сделай сводку", reply_to=ack["message_id"])  # ответ на сообщение бота
    wait_files(env, lambda f: f.get("b.xlsx") == "T-0002")
    assert not any("в эту задачу?" in t for t in L.W.texts())


def test_yes_takes_all_listed_files(env):
    """(в) «Да — все» → все перечисленные файлы в задаче, один вопрос на все (2-А)."""
    started(env)
    L.W.say_file(OWNER, "a.xlsx", b"PK-a")
    L.W.wait_sent("Файл получен: a.xlsx")
    L.W.say_file(OWNER, "b.docx", b"PK-b")
    L.W.wait_sent("Файл получен: b.docx")
    L.W.say(OWNER, "задача: сведи два файла в отчёт")
    q = L.W.wait_sent("T-0001: взять файлы «a.xlsx», «b.docx» в эту задачу?")
    L.W.press(OWNER, q["markup"]["inline_keyboard"][0][0]["callback_data"])
    L.W.wait_sent("Беру файлы в задачу T-0001")
    wait_files(env, lambda f: f == {"a.xlsx": "T-0001", "b.docx": "T-0001"})
    L.W.wait_sent("T-0001: план", timeout=60)
    assert len([t for t in L.W.texts() if "в эту задачу?" in t]) == 1


def test_no_answer_in_time_task_goes_without_file_and_late_yes_takes_nothing(env):
    """1-А: нет ответа за срок → задача идёт без файла, одна строка «Файл … в задачу не взят»; «Да» после
    срока — файл в задачу уже не попадает."""
    started(env, STRONG_FILES_WAIT_SEC="3")
    L.W.say_file(OWNER, "prais.xlsx", b"PK-fake")
    L.W.wait_sent("Файл получен")
    L.W.say(OWNER, "задача: сделай калькулятор веса листа")
    q = L.W.wait_sent("T-0001: взять файл «prais.xlsx» в эту задачу?")
    L.W.wait_sent("T-0001: Файл «prais.xlsx» в задачу не взят", timeout=60)
    L.W.wait_sent("T-0001 · план готов", timeout=60)
    L.W.press(OWNER, q["markup"]["inline_keyboard"][0][0]["callback_data"])
    L.W.wait_sent("Время ответа вышло — файл в задачу T-0001 не взят")
    time.sleep(1)
    assert files(env) == {"prais.xlsx": None}


def test_stop_while_waiting_answer_stops_task(env):
    """Пока задача ждёт ответа, «СТОП» действует: задача остановлена, файл не взят."""
    started(env)
    L.W.say_file(OWNER, "prais.xlsx", b"PK-fake")
    L.W.wait_sent("Файл получен")
    L.W.say(OWNER, "задача: сделай калькулятор веса листа")
    q = L.W.wait_sent("T-0001: взять файл «prais.xlsx» в эту задачу?")
    L.W.say(OWNER, "стоп")
    L.W.wait_sent("СТОП")
    env["wait_status"]("T-0001", "остановлена")
    L.W.press(OWNER, q["markup"]["inline_keyboard"][0][0]["callback_data"])
    L.W.wait_sent("уже остановлена или завершена — файл не взят")
    assert files(env) == {"prais.xlsx": None} and not L.W.kinds("T-0001-plan")


def test_project_tasks_never_take_files(env):
    """К задачам проекта файлы не прикрепляются никогда, вопроса нет."""
    import test_projects as P
    L.W.say_file(OWNER, "prais.xlsx", b"PK-fake")                # придёт до пары — не скачан; ниже — после
    P.start_project(env)
    L.W.say_file(OWNER, "prais2.xlsx", b"PK-fake")
    L.W.wait_sent("Файл получен: prais2.xlsx")
    L.W.wait_sent("этап 1 «модули расчёта веса» готов ✅", timeout=300)
    assert files(env).get("prais2.xlsx") is None
    assert not any("в эту задачу?" in t for t in L.W.texts())


def test_plain_caption_with_task_in_same_turn_links_file(tmp_path, monkeypatch):
    """5-А: подпись к файлу — обычная фраза, Стронг ставит задачу в этом же ходе (turn = это сообщение) —
    связь; задача из другого хода — нет."""
    from core import app, settings as S
    from core.store import Store
    st = Store(tmp_path / "c.sqlite")
    monkeypatch.setattr(app, "store", st)
    monkeypatch.setattr(S, "LAUNCH", True)
    monkeypatch.setattr(app, "event", lambda *a, **k: None)
    for uid, name in ((5, "a.xlsx"), (7, "b.xlsx")):
        st.save_update(uid, OWNER, "private", OWNER, "посчитай")
        st.save_file(uid, f"f{uid}", name, 10)
        row = st.update_files(uid)[0]
        st.file_saved(row["id"], str(tmp_path / name), "0" * 64, 10)
    new_task = getattr(app.step_new_task, "__wrapped__", app.step_new_task)
    r = new_task("посчитай цены", "turn:5:0", 5)
    assert [f["name"] for f in st.task_files(r["task_id"])] == ["a.xlsx"]
    r2 = new_task("сделай сводку", "turn:9:0", 9)                 # другой ход, без ответа на файл
    assert st.task_files(r2["task_id"]) == []
    assert [f["name"] for f in st.pending_files(S.ATTACH_PENDING_SEC)] == ["b.xlsx"]
