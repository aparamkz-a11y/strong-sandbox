"""Р1 (ДОСТРОЙКА-1): короткая сводка состояния STRONG для собеседника.

Перед каждым ответом Hermes получает её от ядра (вместе с сообщением владельца, в историю не пишется) и по ней
отвечает на «жду», «что происходит?», «как дела?». Только чтение базы ядра: ничего не меняет; содержимого файлов
нет — номера, статусы, начало текста задачи (до 40 знаков) и счётчики.
"""
from __future__ import annotations

import time

from . import settings as S

PROJECT_LIVE = ("идёт", "пауза", "остановлен", "блокер", "ждёт утверждения", "совет")
WAITING = ("ждёт разрешения",)
DONE = ("сдана",)
BRIEF_MAX = 800


def _hm(ts: float) -> str:
    return time.strftime("%H:%M", time.gmtime(ts + 5 * 3600))


def _short(text: str, n: int = 40) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def state_brief(st, stopped: bool, now: float | None = None, limit: int = BRIEF_MAX) -> str:
    """Проекты и их статус; задачи (идёт, ждёт кнопки, блокер, сдано за сутки); последние итоги; расход за сутки."""
    from .store import FINAL
    now = time.time() if now is None else now
    since = now - 24 * 3600
    lines = [f"[Состояние STRONG на {_hm(now)} по Астане — факты ядра, только чтение]",
             "Режим: " + ("СТОП (снимает владелец командой /go)" if stopped else "работа") + "."]
    live = st.projects(PROJECT_LIVE)
    if live:
        lines.append("Проекты: " + "; ".join(f"{p['id']} «{_short(p.get('name') or '', 30)}» — {p['status']}, "
                                             f"этап {p.get('stage_no') or 0}" for p in live[:3])
                     + (f" и ещё {len(live) - 3}" if len(live) > 3 else "") + ".")
        blocked = [f"{p['id']} {t['key']}" for p in live for t in st.ptasks(p["id"]) if t["status"] == "блокер"]
    else:
        lines.append("Проекты: идущих нет.")
        blocked = []
    tasks = st.tasks(40)
    going = [t for t in tasks if t["status"] not in FINAL and t["status"] not in WAITING]
    waiting = [t for t in tasks if t["status"] in WAITING]
    done = [t for t in tasks if t["status"] in DONE and (t.get("updated_at") or 0) >= since]
    finished = [t for t in tasks if t["status"] in FINAL][:3]
    if going:
        lines.append("Идёт: " + "; ".join(f"{t['id']} ({t['status']}) «{_short(t['text'])}»" for t in going[:3])
                     + (f" и ещё {len(going) - 3}" if len(going) > 3 else "") + ".")
    if waiting:
        lines.append("Ждут кнопки владельца: " + ", ".join(t["id"] for t in waiting[:5]) + ".")
    if blocked:
        lines.append("Блокеры: " + ", ".join(blocked[:5]) + ".")
    lines.append(f"Сдано за сутки: {len(done)}" + (" (" + ", ".join(t["id"] for t in done[:5]) + ")" if done else "")
                 + ".")
    if finished:
        lines.append("Последние итоги: " + "; ".join(f"{t['id']} — {t['status']}" for t in finished) + ".")
    if not going and not waiting and not blocked and not any(p["status"] == "идёт" for p in live):
        lines.append("Сейчас ничего не идёт.")
    lines.append(f"Расход сегодня: задач {st.used('tasks')} из {S.MAX_TASKS_PER_DAY}, запусков исполнителя "
                 f"{st.used('fires')} из {S.MAX_FIRES_PER_DAY}, обращений к модели {st.used('model_calls')} из "
                 f"{S.MAX_MODEL_CALLS_PER_DAY}, к архитекторам {st.used('arch_calls')} из {S.MAX_ARCH_CALLS_PER_DAY}.")
    text = "\n".join(lines)
    if len(text) > limit:                    # сначала режем середину (длинные списки), заголовок и расход — всегда
        head, tail = lines[:2], lines[-1]
        body = "\n".join(lines[2:-1])
        room = limit - len("\n".join(head)) - len(tail) - 4
        text = "\n".join(head) + "\n" + body[:max(0, room - 1)] + "…\n" + tail
    return text
