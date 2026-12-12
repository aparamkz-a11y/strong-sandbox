"""Правила строгого режима структурированного ответа Codex (--output-schema): у каждого объекта все
свойства перечислены в required и additionalProperties: false; ключи — только из набора, который уже
прошёл вживую (планы, ревью, вердикты), плюс integer."""
from __future__ import annotations

ALLOWED = {"type", "properties", "required", "additionalProperties", "items", "enum", "maxItems", "maxLength"}
TYPES = {"object", "array", "string", "boolean", "integer"}


def strict_problems(schema: dict, path: str = "$") -> list[str]:
    out: list[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: не объект схемы"]
    extra = set(schema) - ALLOWED
    if extra:
        out.append(f"{path}: неподдерживаемые ключи {sorted(extra)}")
    t = schema.get("type")
    if t not in TYPES:
        out.append(f"{path}: тип {t!r}")
    if t == "object":
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            out.append(f"{path}: нет properties")
            props = {}
        if sorted(schema.get("required") or []) != sorted(props):
            out.append(f"{path}: required не равен списку свойств")
        if schema.get("additionalProperties") is not False:
            out.append(f"{path}: additionalProperties не false")
        for k, v in props.items():
            out += strict_problems(v, f"{path}.{k}")
    if t == "array":
        out += strict_problems(schema.get("items"), f"{path}[]")
    return out
