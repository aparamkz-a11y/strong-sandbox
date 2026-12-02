"""Общая настройка тестов.

Задача 18 (решение GPT по PR #7). В тестах «GitHub» — локальный голый репозиторий, и git push
запускает приёмную сторону (git receive-pack) своим дочерним процессом. Ядро прерывает отправку
«ИДИ» через killpg — сигнал всей группе процессов git push. В тестах он доставал и приёмную
сторону: если удар приходился на запись ссылки, на «GitHub» оставался замок
refs/heads/strong-flag.lock, и все следующие отправки в этом тесте падали (31 сбой из 150 на стенде).
У настоящего GitHub приёмная сторона — на сервере, killpg её не достаёт.

Поэтому в тестах приёмная сторона запускается в отдельной сессии процессов (setsid), как сервер:
прерывание отправки обрывает только сторону ядра, приёмная сторона сама доводит или бросает
операцию. Рабочий механизм ядра (killpg) не меняется — меняется только тестовая среда.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Отправка в любой локальный путь (так в тестах устроен «GitHub») идёт через транспорт ext:
# git запускает приёмную сторону маленьким сценарием — «setsid git receive-pack <путь>» в отдельной
# сессии — и общается с ней по протоколу git, как с сервером. Вывод ошибок приёмной стороны идёт в
# receive-pack.log внутри «GitHub», а не в канал ядра: иначе прерванная отправка ждала бы, пока
# приёмная сторона закончит (у настоящего GitHub такого общего канала нет).
# Отдельная запись remote.origin.receivepack не годится: git начинает считать, что удалённый
# репозиторий origin уже есть, и ядро не может его настроить.
_WRAPPER = Path(tempfile.mkdtemp(prefix="strong-receive-")) / "receive-pack"
_WRAPPER.write_text('#!/bin/sh\nexec setsid git "$1" "$2" 2>>"$2/receive-pack.log"\n')
_WRAPPER.chmod(0o755)
TEST_GIT_CONFIG = {
    f"url.ext::{_WRAPPER} %s /.pushInsteadOf": "/",
    "protocol.ext.allow": "always",
}


def _isolate_receive_pack() -> None:
    """Во всех git-процессах тестов, включая ядро и хуки, которые тесты запускают отдельными
    процессами (они наследуют окружение)."""
    n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    present = {os.environ.get(f"GIT_CONFIG_KEY_{i}") for i in range(n)}
    for key, value in TEST_GIT_CONFIG.items():
        if key not in present:
            os.environ[f"GIT_CONFIG_KEY_{n}"] = key
            os.environ[f"GIT_CONFIG_VALUE_{n}"] = value
            n += 1
    os.environ["GIT_CONFIG_COUNT"] = str(n)


_isolate_receive_pack()


def hang_hook(seconds: int) -> str:
    """Хук приёма «GitHub», который зависает на любом флаге «ИДИ».

    Отправку ядро обрывает, а приёмная сторона в отдельной сессии продолжает ждать — как сервер,
    который не заметил обрыва. Чтобы зависшие проверки не жили дольше теста, хук ждёт по 0,2 с и
    отклоняет «ИДИ», как только в репозитории появится файл release-hang (его кладут фикстуры при
    завершении теста). Без него через seconds секунд «ИДИ» принимается, как раньше."""
    return ("#!/bin/sh\n"
            "while read old new ref; do\n"
            "  if git cat-file -p \"$new:flag.txt\" 2>/dev/null | grep -q '\"state\":\"GO\"'; then\n"
            f"    i=0; while [ $i -lt {seconds * 5} ]; do\n"
            "      [ -e release-hang ] && exit 1\n"
            "      sleep 0.2; i=$((i + 1))\n"
            "    done\n"
            "  fi\n"
            "done\n"
            "exit 0\n")
