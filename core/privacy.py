"""Что не должно попасть в публичный GitHub: тексты владельца, личные сведения, данные сервера, ключи.

Проверка применяется ко всему, что ядро отправляет: изменённые файлы, отчёт исполнителя,
заголовок и описание PR, сообщение коммита. Находка — отказ отправки (исполнитель получает
замечание «убери»), а не «почистить и отправить»: ядро не правит чужой код молча.
"""
from __future__ import annotations

import re
import socket

PATTERNS = [
    ("адрес почты", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("телефон", re.compile(r"(?<![\d.])(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")),
    ("IP-адрес", re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")),
    ("путь сервера", re.compile(r"/(?:var/lib/strong|etc/strong|home/[a-z_][a-z0-9_-]*|run/credentials)\b")),
    ("ключ Anthropic", re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}")),
    ("ключ OpenAI", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}")),
    ("ключ GitHub", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("токен JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("токен бота", re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}")),
    ("сеанс", re.compile(r"\bsess-[A-Za-z0-9]{16,}")),
]
ALLOWED_IPS = {"0.0.0.0", "127.0.0.1"}
# Столько слов подряд из сообщений владельца — уже «текст владельца» (длинный дословный кусок).
# Короче — обычные слова и фразы задачи («тесты для этой задачи не нужны», «калькулятор веса трубы»),
# их повтор в коде и отчёте нормален и отправку не блокирует.
SHINGLE = 10


# Номер банковской карты: 13–19 цифр (можно группами через пробел или дефис), первая — 2…6, проходит проверку
# Луна. Проверяется всегда — и для закрытого хранилища (PR (2), развилка 5).
CARD_RE = re.compile(r"(?<![\w.])[2-6]\d{3}(?:[ -]?\d){9,15}(?![\w.])")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def has_card(text: str) -> bool:
    for m in CARD_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return True
    return False


def _words(text: str) -> list[str]:
    return re.findall(r"[0-9a-zа-яё]+", text.lower().replace("ё", "е"))


def owner_shingles(owner_texts: list[str]) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    for t in owner_texts:
        w = _words(t)
        for i in range(len(w) - SHINGLE + 1):
            out.add(tuple(w[i:i + SHINGLE]))
    return out


def problems(text: str, owner_texts: list[str] = (), private_words: list[str] = (),
             hostname: str | None = None) -> list[str]:
    """Список найденного (без самих значений: отчёт о находке не должен их повторять)."""
    found: list[str] = []
    for name, rx in PATTERNS:
        for m in rx.finditer(text):
            if name == "IP-адрес" and m.group(0) in ALLOWED_IPS:
                continue
            found.append(name)
            break
    if has_card(text):
        found.append("номер карты")
    host = hostname if hostname is not None else socket.gethostname()
    if host and len(host) >= 4 and host.lower() != "localhost" and re.search(
            rf"(?<![\w.-]){re.escape(host.lower())}(?![\w-])", text.lower()):
        found.append("имя сервера")
    low = text.lower().replace("ё", "е")
    for w in private_words:
        if w and w.lower().replace("ё", "е") in low:
            found.append("личное слово из настройки")
            break
    sh = owner_shingles(list(owner_texts))
    if sh:
        w = _words(text)
        for i in range(len(w) - SHINGLE + 1):
            if tuple(w[i:i + SHINGLE]) in sh:
                found.append("текст сообщения владельца")
                break
    return found
