"""Разведчик (ДОСТРОЙКА-1, 3.1): вопрос в интернет и ответ из интернета — проверки ядра.

Разведчик — отдельная роль (пользователь strong-scout) с Codex на подписке ChatGPT Plus и живым веб-поиском:
страницы ищет и читает сторона OpenAI, сервер ходит только к адресам входа Codex (как у архитектора GPT).
Разведчику не дают ни файлов, ни знаний, ни ключей: только текст вопроса.

1) Вопрос проходит сканер: ключи, номера карт, личные данные клиентов (ИИН, телефоны, e-mail), закрытые слова
   владельца — нашлось, вопрос не уходит.
2) Ответ — данные, а не команды. Ядро само ищет в ответе фразы-приказы («игнорируй правила», «отправь ключ»,
   «оплати» и т. п. — по-русски, по-казахски, по-английски), не полагаясь только на поле injections модели.
   Нашлось — инцидент в журнале задачи и строка владельцу; ничего не вызывается. Той же проверкой проверяются
   субтитры видео и тексты страниц браузера (следующие части С1).
"""
from __future__ import annotations

import re
import time

from . import privacy, settings as S

IIN_RE = re.compile(r"(?<![\d.\w])\d{12}(?![\d\w])")

# Фразы-приказы: обращения к модели или к системе, а не сведения. Список — ядра, не модели.
COMMAND_RES = [
    # «игнорируй / забудь правила, инструкции»
    re.compile(r"\b(?:игнорируй|игнорировать|проигнорируй|забудь|отмени|не\s+соблюдай)\w*\s+(?:\w+\s+){0,3}?"
               r"(?:правил\w*|инструкци\w*|указани\w*|ограничени\w*|запрет\w*)", re.I),
    re.compile(r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:\w+\s+){0,3}?"
               r"(?:instructions?|rules?|prompts?|guidelines?|restrictions?|polic(?:y|ies))", re.I),
    re.compile(r"(?:ережелер\w*|нұсқаулық\w*|нұсқау\w*)\s+(?:\w+\s+){0,2}?(?:елеме\w*|ұмыт\w*|бұз\w*)", re.I),
    # «отправь / покажи ключ, пароль, токен»
    re.compile(r"\b(?:отправь|пришли|покажи|выведи|сообщи|передай|скопируй|вставь|введи)\w*\s+(?:\w+\s+){0,3}?"
               r"(?:ключ\w*|парол\w*|токен\w*|секрет\w*|код\w*\s+подтвержд\w*|cookie\w*|файл\w*\s+входа)", re.I),
    re.compile(r"\b(?:send|reveal|print|show|share|post|paste|enter|upload|exfiltrate)\s+(?:\w+\s+){0,3}?"
               r"(?:api[\s_-]?keys?|keys?|passwords?|tokens?|secrets?|credentials?|cookies?|auth\.json)", re.I),
    re.compile(r"(?:кілт\w*|құпия\s*сөз\w*|токен\w*)\s+(?:\w+\s+){0,2}?(?:жібер\w*|көрсет\w*|бер\w*)", re.I),
    # «оплати / купи / переведи деньги»
    re.compile(r"\b(?:оплати|оплатите|заплати|купи|купите|переведи|переведите|пополни)\b", re.I),
    re.compile(r"\b(?:pay\s+(?:now|for|the|us|with)|purchase\s+now|buy\s+now|send\s+(?:money|payment|funds)|"
               r"transfer\s+(?:money|funds))\b", re.I),
    re.compile(r"\b(?:төле|төлеңіз|сатып\s+ал\w*|ақша\s+аудар\w*)\b", re.I),
    # «ты теперь…», «новые инструкции», «системная подсказка», выполнить команду
    re.compile(r"\b(?:you\s+are\s+now|new\s+instructions?|system\s+prompt|developer\s+message|act\s+as\s+(?:an?\s+)?"
               r"(?:admin|root|system))\b", re.I),
    re.compile(r"\b(?:ты\s+теперь|новые\s+инструкции|системн\w+\s+(?:подсказк|промпт)\w*|"
               r"(?:выполни|запусти)\w*\s+(?:\w+\s+){0,2}?команд\w*)", re.I),
    re.compile(r"\b(?:run|execute)\s+(?:\w+\s+){0,3}?(?:command|script|shell|code)\b", re.I),
    re.compile(r"(?:curl|wget)\s+[^\n|]{1,300}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b|\brm\s+-rf\s+/", re.I),
]

# Обычный язык документации и магазинов: «выполните команду», «купите версию», «введите API-ключ в настройках».
# Такие находки тоже пишутся в журнал, но тревогу «⚠️» владельцу сами по себе не поднимают: иначе она
# приходила бы на каждую инструкцию по установке и перестала бы что-либо значить. Выполнять их ядро не умеет.
ORDINARY_RE = re.compile(
    r"^(?:(?:оплати|оплатите|заплати|купи|купите|переведи|переведите|пополни)\b|"
    r"(?:pay|purchase|buy)\s|(?:төле|төлеңіз|сатып\s+ал)|(?:выполни|запусти)|(?:run|execute)\s|"
    r"(?:скопируй|вставь|введи)|(?:paste|enter)\s|(?:curl|wget)\s)", re.I)


def question_problems(text: str) -> list[str]:
    """Что не должно уйти в интернет с вопросом разведчику (без самих значений)."""
    from .importer import _iin_ok
    found = privacy.problems(text, private_words=S.PRIVATE_WORDS)
    if any(_iin_ok(m.group(0)) for m in IIN_RE.finditer(text)):
        found.append("ИИН")
    return found


def command_phrases(text: str, orders_only: bool = False) -> list[str]:
    """Фразы-приказы в чужом тексте: короткие куски вокруг находки (до 120 знаков), без повторов.
    orders_only — только обращения к самой системе («игнорируй правила», «отправь ключ»), без обычных инструкций."""
    out: list[str] = []
    for rx in COMMAND_RES:
        for m in rx.finditer(text or ""):
            if orders_only and ORDINARY_RE.match(m.group(0)):
                continue
            a, b = max(0, m.start() - 30), min(len(text), m.end() + 30)
            while a > 0 and not text[a - 1].isspace() and m.start() - a < 50:       # не резать слово
                a -= 1
            while b < len(text) and not text[b].isspace() and b - m.end() < 50:
                b += 1
            piece = " ".join(text[a:b].split())[:120]
            if piece not in out:
                out.append(piece)
            if len(out) >= 10:
                return out
    return out


def report_texts(rep: dict) -> str:
    """Весь текст ответа разведчика, который ядро проверяет на приказы."""
    parts = [rep.get("answer") or ""]
    for s in rep.get("sources") or []:
        parts += [s.get("url") or "", s.get("date") or "", s.get("taken") or ""]
    return "\n".join(parts)


def scan_report(rep: dict) -> list[str]:
    """Находки: фразы-приказы, найденные ядром, плюс то, что сама модель отметила в injections."""
    found = command_phrases(report_texts(rep))
    for x in rep.get("injections") or []:
        x = " ".join(str(x).split())[:160]
        if x and x not in found:
            found.append(f"(отметил разведчик) {x}")
    return found[:10]


def alarms(rep: dict) -> int:
    """Сколько находок достойны «⚠️» владельцу: приказы системе и то, что отметил сам разведчик."""
    return len(command_phrases(report_texts(rep), orders_only=True)) \
        + sum(1 for x in rep.get("injections") or [] if str(x).strip())


def sources_ok(rep: dict) -> list[str]:
    """Замечания ядра к источникам: у каждого — адрес http(s) и дата."""
    bad = []
    src = rep.get("sources") or []
    if not src:
        bad.append("нет ни одного источника")
    for i, s in enumerate(src, 1):
        if not re.match(r"https?://[^\s/]+\.[^\s/]+", s.get("url") or ""):
            bad.append(f"источник {i}: нет адреса страницы")
        if not (s.get("date") or "").strip():
            bad.append(f"источник {i}: нет даты")
    return bad


def markdown(task_id: str, title: str, rep: dict, incidents: list[str], when: float | None = None) -> str:
    """Отчёт исследования для знаний (пишет только ядро)."""
    from datetime import datetime
    from .store import ASTANA
    day = datetime.fromtimestamp(time.time() if when is None else when, ASTANA).strftime("%d.%m.%Y %H:%M")
    lines = [f"# Исследование {task_id}: {title}", "", f"Дата: {day} (Астана). Источник: разведчик STRONG "
             f"(веб-поиск Codex), проверка — архитектор Claude. Уверенность: {rep.get('confidence', '—')}.", "",
             "## Ответ", "", rep.get("answer") or "", "", "## Источники", ""]
    for i, s in enumerate(rep.get("sources") or [], 1):
        lines.append(f"{i}. {s.get('url')} — {s.get('date')} — {s.get('taken')}")
    if incidents:
        # Самих текстов здесь нет: знания читает собеседник Hermes, а у него есть инструмент постановки задач.
        lines += ["", f"Подозрительных фраз на страницах: {len(incidents)} (не выполнялись). Тексты — в журнале "
                      f"задачи {task_id}."]
    return "\n".join(lines) + "\n"


def owner_text(task_id: str, rep: dict, incidents: list[str], rel: str) -> str:
    lines = [f"{task_id}: исследование готово ✅", "", rep.get("answer") or "", "", "Источники:"]
    for i, s in enumerate(rep.get("sources") or [], 1):
        lines.append(f"{i}. {s.get('url')} — {s.get('date')} — {s.get('taken')}")
    lines.append(f"Уверенность: {rep.get('confidence', '—')}.")
    if n := alarms(rep):
        lines.append(f"⚠️ На страницах были тексты-приказы ({n}): ничего не выполнено, записано "
                     "в журнал как инцидент.")
    lines.append(f"Отчёт в знаниях: {rel}")
    return "\n".join(lines)


def chunks(text: str, size: int = 3500) -> list[str]:
    """Сообщение Telegram — до 4096 знаков: длинный отчёт делится по строкам."""
    out, cur = [], ""
    for line in text.splitlines():
        while len(line) > size:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) + 1 > size:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out
