"""Процессы DBOS между обновлениями ядра.

DBOS при запуске поднимает только ждущие процессы ТЕКУЩЕЙ версии приложения. Раньше версия считалась
хешем исходников процессов, и любое изменение кода процесса молча оставляло идущие проекты без процесса
(P-002 после bb17163). Теперь:

- Версия приложения постоянная (APP_VERSION). Меняется только сознательно, в PR с объяснением и с
  переносом ждущих процессов в том же PR. Правка кода процесса — через DBOS.patch (порядок шагов у уже
  идущих процессов не меняется); отпечаток исходников процессов проверяет тест.
- Разовый перенос (migrate): процессы проектов прежних версий — форком с первого шага без записанного
  результата на текущую версию; после успешного форка старый процесс отменяется. Номер текущего процесса
  проекта — отметка в нашей базе (kv project_wf:<проект>); через неё идут wake, ответы на карточку,
  «стоп», «продолжить». P-001 (неудачная попытка 11.12) закрывается.
- Сторож (watchdog) при каждом запуске: у каждого проекта в работе и у каждой незавершённой задачи есть
  живой процесс текущей версии; нет — сообщение владельцу и запись в журнал.
"""
from __future__ import annotations

import logging
import os

from dbos import DBOS, SetWorkflowID

log = logging.getLogger("strong.recovery")

# Постоянная версия приложения. Менять только в PR: с объяснением, почему обновление несовместимо с
# идущими процессами, и с переносом их в том же PR. STRONG_APP_VERSION — только для тестов.
APP_VERSION = os.environ.get("STRONG_APP_VERSION") or "strong-core-1"

LIVE = ("PENDING", "ENQUEUED")
PROJECT_LIVE = ("совет", "ждёт утверждения", "идёт", "пауза", "остановлен", "блокер")
MIGRATION_KEY = f"dbos_migrated:{APP_VERSION}"
ENDED = ("SUCCESS", "ERROR")
# Решение архитектора 12.12 (развилка 4): P-001 при переносе не поднимается, а закрывается.
CLOSE = {"P-001": "первая попытка 11.12 не удалась: роль отклоняла задания с номером проекта P-NNN "
                  "(исправлено в 01419be); проект повторён как P-002",
         # решение архитектора (часть 2а PR (2)): P-002 закрывается тем же разовым закрытием
         "P-002": "учебный проект, испытание проектного режима завершено 12.12"}


def project_wf(store, pid: str) -> str:
    """Номер текущего процесса проекта: после переноса — форк, иначе исходный project-<pid>."""
    return store.get(f"project_wf:{pid}") or f"project-{pid}"


def _status(wid: str):
    try:
        return DBOS.get_workflow_status(wid)
    except Exception:
        return None


def alive(wid: str) -> bool:
    s = _status(wid)
    return bool(s) and s.status in LIVE and (s.app_version or APP_VERSION) == APP_VERSION


def first_unrecorded_step(wid: str) -> int:
    """Первый шаг процесса без записанного результата: с него форк продолжает, результаты шагов до него
    копируются (DBOS записывает шаг только по завершении)."""
    done = {s["function_id"] if isinstance(s, dict) else s.function_id for s in DBOS.list_workflow_steps(wid)}
    n = 1
    while n in done:
        n += 1
    return n


def migrate(store, remember=None) -> list[str]:
    """Разовый перенос процессов проектов прежних версий. Повтор после сбоя безопасен: форк с тем же
    номером не создаётся второй раз, отметка о переносе ставится в конце."""
    if store.get(MIGRATION_KEY):
        return []
    done: list[str] = []
    old = [w for w in DBOS.list_workflows(status=list(LIVE)) or []
           if (w.workflow_id or "").startswith("project-P-") and (w.app_version or "") != APP_VERSION]
    for w in old:
        pid = w.workflow_id[len("project-"):].split(".", 1)[0]
        p = store.project(pid)
        if pid in CLOSE or not p or p["status"] not in PROJECT_LIVE:
            DBOS.cancel_workflow(w.workflow_id)
            if p and p["status"] not in ("отменён", "готов", "ошибка", "истекло"):
                store.project_update(pid, status="отменён")
                why = CLOSE.get(pid, "процесс прежней версии, проект не в работе")
                store.log(pid, "проект закрыт при переносе процессов", reason=why)
                if remember:
                    remember(store, pid, "закрытие проекта", why, "архитектор (перенос процессов 12.12)")
            done.append(f"{pid}: закрыт")
            continue
        n = 2
        while _status(f"project-{pid}.{n}") is not None and not alive(f"project-{pid}.{n}"):
            n += 1                                                   # прежний неудачный форк — следующий номер
        new = f"project-{pid}.{n}"
        if not alive(new):
            start = first_unrecorded_step(w.workflow_id)
            with SetWorkflowID(new):
                DBOS.fork_workflow(w.workflow_id, start, application_version=APP_VERSION)
            store.log(pid, "процесс проекта перенесён", old=w.workflow_id, new=new, step=start,
                      old_version=w.app_version)
        store.set(f"project_wf:{pid}", new)
        DBOS.cancel_workflow(w.workflow_id)                          # прежний — никогда параллельно с новым
        done.append(f"{pid}: {w.workflow_id} → {new}")
    store.set(MIGRATION_KEY, "1")
    return done


CLOSED_KEY = "projects_closed:" + ",".join(sorted(CLOSE))


def close_listed(store, remember=None, stop=None) -> list[str]:
    """Разовое закрытие проектов из CLOSE по номеру проекта — при любом состоянии процесса (ждёт, ERROR,
    SUCCESS, CANCELLED, процесса нет), если проект ещё в работе. Своя отметка: перенос (MIGRATION_KEY) мог
    пройти раньше; новый проект в CLOSE — новая отметка (уже закрытые пропускаются по статусу). Остальные
    проекты с живым статусом и без процесса сторож только сообщает.
    stop(pid) — как «стоп <проект>»: его незавершённые задачи — «остановлена», их слоты и процессы гасятся,
    чтобы задачи закрытого проекта ничего не отправили после закрытия."""
    if store.get(CLOSED_KEY):
        return []
    done = []
    for pid, why in CLOSE.items():
        p = store.project(pid)
        if not p or p["status"] not in PROJECT_LIVE:
            continue
        wid = project_wf(store, pid)
        s = _status(wid)
        if s is not None and s.status not in ENDED:
            DBOS.cancel_workflow(wid)                                  # ждущий процесс — не поднимать
        if stop:
            stop(pid)
        store.project_update(pid, status="отменён")
        store.log(pid, "проект закрыт при переносе процессов", reason=why)
        if remember:
            remember(store, pid, "закрытие проекта", why, "архитектор (перенос процессов 12.12)")
        done.append(f"{pid}: закрыт")
    store.set(CLOSED_KEY, "1")
    return done


def orphan(wid: str) -> bool:
    """Процесса нет, он отменён или ждёт под другой версией. Завершённый (SUCCESS/ERROR) — не сирота
    обновления: так сторож не путает процесс, закончившийся во время проверки."""
    s = _status(wid)
    return s is None or (s.status not in ENDED and not alive(wid))


def watchdog(store, final: tuple) -> dict:
    """Сирот не бывает молча: проект в работе без живого процесса — сообщение владельцу (данные целы,
    нужна правка архитектора); незавершённая задача без процесса — «остановлена» (задачу проекта
    планировщик поставит заново, обычную владелец поставит сам)."""
    lines, orphans = [], {"projects": [], "tasks": []}
    for p in store.projects(PROJECT_LIVE):
        wid = project_wf(store, p["id"])
        if not alive(wid) and (store.project(p["id"]) or {}).get("status") in PROJECT_LIVE:
            orphans["projects"].append(p["id"])
            lines.append(f"{p['id']}: после обновления процесс проекта не поднят — нужна правка архитектора. "
                         "Данные целы.")
    # сторож запускается не сразу после DBOS.launch (app.startup_watchdog): поднятые ходы владельца успевают
    # запустить процессы созданных ими задач
    marks = ",".join("?" * len(final))
    rows = store._x(f"SELECT id FROM tasks WHERE status NOT IN ({marks})", tuple(final)).fetchall()
    mine = []
    for (tid,) in rows:
        if not orphan(f"task-{tid}"):
            continue
        orphans["tasks"].append(tid)
        store.update_task(tid, status="остановлена")
        store.log(tid, "остановлена: нет процесса после обновления")
        if not store.card(tid).get("project"):        # задачу проекта планировщик поставит заново сам
            mine.append(tid)
    if mine:
        lines.append(f"Задачи без процесса после обновления остановлены: {', '.join(mine[:20])}"
                     + (" и др." if len(mine) > 20 else "") + " — нужные поставьте заново. Данные целы.")
    return {"lines": lines, **orphans}
