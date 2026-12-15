"""Схемы ответов ролей и их проверка.

Ответ модели — данные, а не команды: ядро берёт из него только поля схемы, проверяет типы и длины.
Ни одно поле не меняет права, пути или режим: разрешённые пути ядро вычисляет само и пропускает
через список запретов (settings.FORBIDDEN).

Схемы — в форме, которую принимают и Claude Code (--json-schema), и Codex (--output-schema,
строгий режим: все поля обязательны, лишних полей нет).
"""
from __future__ import annotations

import hashlib
import json
import re

TASK_ID_RE = re.compile(r"T-\d{4}")


def _arr(max_items: int = 12) -> dict:
    return {"type": "array", "items": {"type": "string", "maxLength": 400}, "maxItems": max_items}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


PLAN = _obj({
    # вид задачи: code — программа в песочнице (ветка, PR); work — документы, таблицы, отчёты, расчёты
    # файлами владельцу, без пути в GitHub. Предлагает совет, проверяет ядро (launch.step_fix_plan).
    # research (ДОСТРОЙКА-1) — исследование: разведчик ищет и читает открытые страницы, итог — отчёт с источниками
    # владельцу и в знания, без GitHub и файлов результата.
    "kind": {"type": "string", "enum": ["code", "work", "research"]},
    "goal": {"type": "string", "maxLength": 600},
    "steps": _arr(12),
    "files": _arr(30),              # code: файлы и папки, которые исполнитель меняет; work: имена файлов результата
    "keep_out": _arr(12),           # что не трогаем
    "risks": _arr(10),
    "criteria": _arr(12),           # проверяемые критерии готовности
    "continues_task": {"type": "string", "maxLength": 10},   # «T-0001» или пусто
    "owner_questions": _arr(5),
    "cost_estimate": {"type": "string", "maxLength": 300},
})

REVIEW = _obj({                     # ответ архитектора Claude на план
    "agree": {"type": "boolean"},
    "edits": _arr(10),
    "position": {"type": "string", "maxLength": 400},   # позиция в 3 строках для владельца
})

VERDICT = _obj({                    # проверка результата
    "verdict": {"type": "string", "enum": ["ПРИНЯТЬ", "ДОРАБОТАТЬ"]},
    "remarks": _arr(10),             # только блокирующее: основание для доработки
    "wishes": _arr(10),              # пожелания (в т. ч. входы вне диапазонов): в отчёт и память, приёмку не блокируют
    "summary": {"type": "string", "maxLength": 400},
})

REPORT_KEYS = ("task_id", "status", "summary", "files", "tests")

# ---------------------------------------------------------------- ПРОЕКТНЫЙ РЕЖИМ
PTASK = _obj({                      # задача проекта
    "key": {"type": "string", "maxLength": 12},          # «1.2»: этап.номер
    "title": {"type": "string", "maxLength": 160},
    "text": {"type": "string", "maxLength": 1500},       # поручение исполнителю — как задача владельца
    "deps": _arr(8),                                      # ключи задач, после которых можно начинать
    "criteria": _arr(8),                                  # критерии приёмки, проверяемые
})

PROJECT_PLAN = _obj({               # план проекта (GPT пишет, Claude согласует)
    "name": {"type": "string", "maxLength": 40},          # короткое имя: «стоп <имя>»
    "goal": {"type": "string", "maxLength": 600},
    "done": _arr(8),                                      # критерий готовности проекта
    "stages": {"type": "array", "maxItems": 8, "items": _obj({
        "no": {"type": "integer"},
        "title": {"type": "string", "maxLength": 160},
        "goal": {"type": "string", "maxLength": 400},
        "tasks": {"type": "array", "maxItems": 12, "items": PTASK},
    })},
    "keep_out": _arr(12),
    "risks": _arr(10),
    "cost_estimate": {"type": "string", "maxLength": 300},
    "owner_questions": _arr(5),
})

REWRITE = _obj({                    # совет переделывает непринятую задачу один раз: делит или переписывает
    "tasks": {"type": "array", "maxItems": 4, "items": PTASK},
    "why": {"type": "string", "maxLength": 400},
})

TRIAGE = _obj({                     # новое поручение владельца против задач проектов
    "verdict": {"type": "string", "enum": ["новое", "дубль", "противоречие", "вне проектов"]},
    "project": {"type": "string", "maxLength": 10},       # «P-001» или пусто
    "task_key": {"type": "string", "maxLength": 12},      # совпавшая / противоречащая задача или пусто
    "question": {"type": "string", "maxLength": 400},     # для противоречия: один вопрос владельцу
    "options": _arr(4),
    "stage_no": {"type": "integer"},                      # для нового: этап, куда добавить (0 — текущий)
})

# ---------------------------------------------------------------- копия CRM (этап 0 проекта, PR (2))
def _paths(max_items: int = 300) -> dict:
    return {"type": "array", "items": {"type": "string", "maxLength": 400}, "maxItems": max_items}


IMPORT_REVIEW = _obj({              # архитектор Claude: список копии и решения по находкам
    "exclude": _paths(),             # пути или папки («dir/»), которые не копировать
    "keep": _paths(),                # из исключённых по умолчанию (данные) и файлов с находками — оставить (точные пути)
    "notes": {"type": "string", "maxLength": 600},
})

IMPORT_VERDICT = _obj({             # оба архитектора: итоговая копия до отправки
    "verdict": {"type": "string", "enum": ["ПРИНЯТЬ", "ДОРАБОТАТЬ"]},
    "exclude": _paths(),             # что убрать из копии (пути или папки «dir/»)
    "remarks": _arr(10),
})

# ---------------------------------------------------------------- разведчик (ДОСТРОЙКА-1)
SCOUT = _obj({                      # ответ разведчика: данные, а не команды
    "answer": {"type": "string", "maxLength": 6000},
    "sources": {"type": "array", "maxItems": 12, "items": _obj({
        "url": {"type": "string", "maxLength": 500},
        "date": {"type": "string", "maxLength": 40},       # дата на странице или дата чтения
        "taken": {"type": "string", "maxLength": 400},     # что взято с этой страницы
    })},
    "confidence": {"type": "string", "enum": ["высокая", "средняя", "низкая"]},
    "injections": _arr(10),          # тексты на страницах, похожие на приказы (что и где) — не выполнялись
})

SCHEMAS = {"plan": PLAN, "review": REVIEW, "verdict": VERDICT, "project_plan": PROJECT_PLAN,
           "rewrite": REWRITE, "triage": TRIAGE, "import_review": IMPORT_REVIEW, "import_verdict": IMPORT_VERDICT,
           "scout": SCOUT}


class SchemaError(ValueError):
    pass


def _check(value, schema: dict, path: str) -> None:
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            raise SchemaError(f"{path}: нужен объект")
        props = schema["properties"]
        missing = [k for k in schema.get("required", []) if k not in value]
        if missing:
            raise SchemaError(f"{path}: нет полей {missing}")
        extra = [k for k in value if k not in props]
        if extra and schema.get("additionalProperties") is False:
            raise SchemaError(f"{path}: лишние поля {extra}")
        for k, sub in props.items():
            if k in value:
                _check(value[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(value, list):
            raise SchemaError(f"{path}: нужен список")
        if len(value) > schema.get("maxItems", 10 ** 6):
            raise SchemaError(f"{path}: слишком много элементов")
        for i, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{i}]")
    elif t == "string":
        if not isinstance(value, str):
            raise SchemaError(f"{path}: нужна строка")
        if len(value) > schema.get("maxLength", 10 ** 6):
            raise SchemaError(f"{path}: слишком длинно")
        if "enum" in schema and value not in schema["enum"]:
            raise SchemaError(f"{path}: недопустимое значение")
    elif t == "boolean":
        if not isinstance(value, bool):
            raise SchemaError(f"{path}: нужно да/нет")
    elif t == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise SchemaError(f"{path}: нужно целое число")


def parse(kind: str, raw) -> dict:
    """Разобрать и проверить ответ роли. raw — dict (структурированный вывод) или текст с JSON."""
    if isinstance(raw, str):
        text = raw.strip()
        m = re.search(r"\{.*\}", text, re.S)       # модель могла обернуть JSON в текст или ```
        if not m:
            raise SchemaError("ответ — не JSON")
        try:
            raw = json.loads(m.group(0))
        except ValueError:
            raise SchemaError("ответ — не JSON") from None
    if kind == "verdict" and isinstance(raw, dict) and "wishes" not in raw:
        raw = dict(raw, wishes=[])                   # ответ прежнего вида (без пожеланий) — как раньше
    _check(raw, SCHEMAS[kind], kind)
    if kind == "plan":
        ct = raw["continues_task"].strip()
        if ct and not TASK_ID_RE.fullmatch(ct):
            raise SchemaError("plan.continues_task: нужен номер вида T-0001 или пусто")
        raw = dict(raw, continues_task=ct)
    return raw


def plan_hash(plan: dict) -> str:
    """Хеш версии плана: разрешение владельца привязано к нему."""
    return hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def validate_report(text: str, task_id: str) -> tuple[dict | None, str]:
    try:
        data = json.loads(text)
    except ValueError:
        return None, "отчёт — не JSON"
    if not isinstance(data, dict) or not set(REPORT_KEYS) <= data.keys():
        return None, f"в отчёте нет полей: {sorted(set(REPORT_KEYS) - set(data or {}))}"
    if data.get("task_id") != task_id:
        return None, "номер задачи в отчёте не совпадает"
    if not isinstance(data.get("files"), list) or not all(isinstance(f, str) for f in data["files"]):
        return None, "в отчёте поле files — не список строк"
    for k in ("status", "summary", "tests"):
        if not isinstance(data.get(k), str) or len(data[k]) > 1000:
            return None, f"в отчёте поле {k} — не строка или слишком длинное"
    return data, ""
