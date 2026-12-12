"""Узкие инструменты Стронга (MCP, stdio). Запускается Hermes от пользователя hermes.

Четыре действия: поставить задачу (или проект), узнать статус, нажать «Стоп», найти в памяти (только чтение).
Мержа, денег, лимитов, ключей здесь нет и не будет — это решает ядро и владелец.
"""
from __future__ import annotations

import json
import os
import urllib.request

from mcp.server.fastmcp import FastMCP

CORE = os.environ.get("STRONG_CORE_URL", "http://127.0.0.1:8650")
KEY = os.environ.get("STRONG_CORE_KEY", "")

mcp = FastMCP("strong")


def _call(method: str, path: str, data: dict | None = None) -> dict:
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(CORE + path, data=body, method=method, headers={
        "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}")
        except ValueError:
            return {"error": f"ядро вернуло {e.code}"}
    except OSError as e:
        return {"error": f"ядро недоступно: {type(e).__name__}"}


@mcp.tool()
def create_task(text: str, turn: int) -> str:
    """Поставить задачу: код в песочнице или работу (документ, таблица, отчёт, расчёт).
    Используй, только когда владелец явно просит что-то сделать. Большое поручение из нескольких частей,
    которое владелец назвал проектом, передай текстом, начинающимся со слова «Проект:».
    text — понятное задание: что сделать и как проверить.
    turn — число из метки [STRONG ход N] в конце последнего сообщения владельца. Без него
    или с чужим номером ядро задачу не примет."""
    r = _call("POST", "/task", {"text": text, "turn": turn})
    if "task_id" in r:
        if r.get("existing"):
            return (f"Задача {r['task_id']} уже принята ядром раньше: повторный вызов вторую задачу не создаёт. "
                    "Подтверждение ядро само добавит к твоему ответу владельцу — не повторяй его.")
        return (f"Задача {r['task_id']} принята ядром. Подтверждение с номером и текстом задания ядро само "
                "добавит к твоему ответу владельцу — не повторяй его.")
    return f"Не принято: {r.get('error')}"


@mcp.tool()
def task_status() -> str:
    """Текущий режим (работа или СТОП) и последние задачи."""
    r = _call("GET", "/status")
    return r.get("text") or f"Ошибка: {r.get('error')}"


@mcp.tool()
def memory_search(query: str) -> str:
    """Найти в памяти STRONG (решения проектов, документы владельца с подписью «в память»).
    Используй, когда владелец спрашивает «что мы решили по …», «что сделано по …». Ответ ядра уже
    содержит имя файла памяти — назови его владельцу."""
    from urllib.parse import quote
    r = _call("GET", "/memory?q=" + quote(query[:200]))
    return r.get("text") or f"Ошибка: {r.get('error')}"


@mcp.tool()
def stop_all() -> str:
    """Немедленно остановить все задачи (СТОП). Возобновляет работу только владелец: команда /go в чате."""
    r = _call("POST", "/stop", {})
    if "stopped" in r:
        return (f"СТОП. Остановлено задач: {r['stopped']}. Ядро уже сообщило это владельцу. "
                "Возобновить может только он: командой /go в этом чате.")
    return f"Ошибка: {r.get('error')}"


if __name__ == "__main__":
    mcp.run()
