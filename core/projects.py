"""ПРОЕКТНЫЙ РЕЖИМ: мандаты, проекты, этапы, планировщик.

Существующий ход задачи (launch.launch_flow: совет → разрешение → исполнитель → проверка путей → PR →
оба архитектора → до 2 доработок) не переделывается: проект раздаёт свои задачи этим же ходом.
Здесь — только новое:
- мандат: разрешение запуска без кнопки там, где его дал владелец (общий мандат v1, мандат проекта),
  и доработка по уже одобренному плану; запись — та же строка approvals, что и от кнопки;
- проект: план проекта советом, карточка-мандат, этапы с веткой этапа, задачи с зависимостями;
- планировщик: готовые задачи — по свободным слотам, параллельно; принятая — в ветку этапа.
"""
from __future__ import annotations

from dbos import DBOS

from . import settings as S

# Общий мандат. Текст — общий для любого сервера STRONG (открытое хранилище): без данных владельца.
MANDATE_V1 = """Общий мандат STRONG, версия 1 — для обычных задач вне проектов.
1. Задача вида «работа» (документы, таблицы, расчёты, разбор ваших файлов) стартует без кнопки. Результат — \
файлами вам в Telegram, в GitHub ничего не уходит.
2. Программы в песочнице (вид «код», открытое хранилище) — только с вашей кнопкой: результат виден всем.
3. Доработки одной задачи по уже одобренному плану (план тот же) идут без новой кнопки.
4. Оплата: все платежи, покупки, подписки, продления и пополнения выполняет лично владелец. STRONG не получает \
доступ к банковским картам, счетам и платёжным системам. Автоматические списания и автопополнения запрещены. \
Бюджет — потолок расходов, а не разрешение тратить. STRONG находит инструменты, сравнивает цены и даёт владельцу \
готовую ссылку для оплаты; после оплаты продолжает работу. Уже оплаченные ресурсы — в пределах утверждённых лимитов.
5. Только с владельцем: влитие в main (STRONG MERGE), правила защиты, новые ключи и доступы, любые траты, \
системы владельца вне STRONG.
6. Команда «отозвать мандат» снимает этот мандат и мандаты проектов: снова кнопка на каждую задачу."""

GENERAL = "general"


def project_scope(pid: str) -> str:
    return f"project:{pid}"


def mandate_card(m: dict) -> str:
    return (f"{m['text']}\n\nМандат: версия {m['version']}, отпечаток {m['sha256'][:12]}.\n"
            "Утвердить? Кнопки ниже. Отозвать в любой момент — «отозвать мандат».")


def mandate_source(store, task_id: str, gen: int) -> str | None:
    """Почему этот запуск можно разрешить без кнопки, или None — нужна кнопка владельца.
    Решает код ядра: вид задачи и проект — из карточки, проверенной ядром (step_fix_plan)."""
    card = store.card(task_id)
    h = card.get("plan_hash")
    if not h:
        return None
    pid = card.get("project")
    if pid:
        p = store.project(pid)
        m = store.mandate_active(project_scope(pid)) if p else None
        if not p or not m or p.get("mandate_id") != m["id"] or p["status"] != "идёт":
            return None
        # открытое хранилище в проекте — только учебный проект, карточку которого владелец утвердил
        # с пометкой «результат будет виден всем»; хранилище задачи — хранилище проекта
        if card.get("kind") != "code" or p["repo"] != S.REPO:
            return None
        return f"мандат проекта {pid} (версия {m['version']})"
    general = store.mandate_active(GENERAL)
    if not general:
        return None
    if gen > 1:
        prev = store.approval(task_id, gen - 1)
        if prev and prev["decision"] == "yes" and prev["plan_hash"] == h:
            return "доработка по одобренному плану"
        return None
    if card.get("kind") == "work":
        return f"общий мандат (версия {general['version']})"
    return None


def ctx():
    from . import launch
    return launch.ctx


def mandate_id(m: dict) -> str:
    return f"M-{m['id']:03d}"


@DBOS.step()
def step_show_mandate() -> str:
    """Команда «мандат»: карточка общего мандата с кнопкой (или «уже действует»)."""
    st = ctx().store
    m = st.mandate_put(GENERAL, MANDATE_V1)
    if m["status"] == "действует":
        return f"Общий мандат версии {m['version']} действует с {_when(m['approved_at'])}. Отозвать — «отозвать мандат»."
    chat = ctx().owner_chat()
    if chat:
        h8 = m["sha256"][:8]
        ctx().tg.send(chat, mandate_card(m), buttons=[[("Утвердить мандат", f"da:{mandate_id(m)}:{h8}"),
                                                       ("Не сейчас", f"net:{mandate_id(m)}:{h8}")]])
    return ""


@DBOS.step()
def step_decide_mandate(mid: int, decision: str, hash_prefix, update_id: int) -> str:
    st = ctx().store
    if decision != "yes":
        return "Мандат не утверждён. Каждая задача — по кнопке, как раньше."
    r = st.mandate_approve(mid, hash_prefix, update_id)
    m = st.mandate(mid) or {}
    ctx().event("mandate", id=mid, scope=m.get("scope"), result=r, version=m.get("version"))
    if r in ("ok", "already"):
        if m.get("scope", "").startswith("project:"):
            return "Проект утверждён."
        return (f"Мандат версии {m['version']} утверждён: «работа» и доработки по одобренному плану — без кнопки, "
                "программы в песочнице — по кнопке.")
    return {"no": "Такого мандата нет.", "stale": "Эта кнопка от другой версии мандата."}.get(r, r)


@DBOS.step()
def step_revoke_mandates() -> str:
    gone = ctx().store.mandates_revoke()
    ctx().event("mandate_revoked", scopes=gone)
    if not gone:
        return "Действующих мандатов нет: каждая задача и так ждёт вашей кнопки."
    return "Мандат отозван. Теперь каждая задача и каждая доработка — только по вашей кнопке."


def _when(ts) -> str:
    from datetime import datetime
    from .store import ASTANA
    return datetime.fromtimestamp(int(ts or 0), ASTANA).strftime("%d.%m %H:%M")


def decide_project(pid: str, decision: str, hash_prefix, update_id: int) -> str:
    return "Проектов пока нет."          # заменяется ходом проекта ниже
