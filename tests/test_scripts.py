"""Скрипты и настройки, которые в тестах ядра не запускаются: синтаксис, права, согласованность."""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ["bin/strong-login", "bin/strong-start", "bin/strong-stop", ".devcontainer/setup.sh"]


@pytest.mark.parametrize("path", SCRIPTS)
def test_script_syntax(path):
    r = subprocess.run(["bash", "-n", str(ROOT / path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("path", SCRIPTS[:3])
def test_commands_are_executable(path):
    assert os.access(ROOT / path, os.X_OK), f"{path}: нет права на запуск"


def test_start_waits_for_core_up_to_30_seconds():
    """Этап А (9.3): после пробуждения Codespace ядро стартует дольше 5 с — было ложное «не запустилось»."""
    text = (ROOT / "bin/strong-start").read_text(encoding="utf-8")
    assert "sleep 5" not in text and text.count("$(seq 1 30)") == 2


def test_ci_runs_in_the_codespace_image():
    """Этап А (9.8): CI шёл на Ubuntu и был зелёным, а в Codespace ядро не запустилось (SQLite 3.40)."""
    image = json.loads((ROOT / ".devcontainer/devcontainer.json").read_text(encoding="utf-8"))["image"]
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert f"container: {image}\n" in ci


def test_executor_instruction_creates_branch_first():
    """Этап А (9.4): исполнитель T-0002 остановился — правило 1 не говорило создать ветку.
    Текст совпадает с живой инструкцией в claude.ai (01.12): ветка уже есть — переключиться,
    отправка с -u, отсутствие upstream — не причина останавливаться."""
    text = (ROOT / "routines/executor.md").read_text(encoding="utf-8")
    assert "git switch -c claude/strong-<номер> origin/main" in text
    assert "git push -u origin claude/strong-<номер>" in text
    assert "не причина останавливаться" in text


def test_executor_instruction_matches_the_hook():
    """Инструкция исполнителя говорит то же, что делает хук: свежая проверка перед каждой командой
    терминала. И не разрешает править саму себя."""
    text = " ".join((ROOT / "routines/executor.md").read_text(encoding="utf-8").split())
    assert "Перед каждой командой терминала хук читает флаг заново" in text
    for folder in (".claude/", ".github/", ".strong/", "core/", "bin/", "hermes/", "routines/"):
        assert folder in text, folder


def test_hermes_knows_the_go_command():
    """Этап А (9.5): на просьбу продолжить Стронг отвечал «может только владелец» без команды."""
    assert "/go" in (ROOT / "hermes/SOUL.md").read_text(encoding="utf-8")


def test_strong_passes_the_turn_number():
    """Ответ GPT на PR #5 (п. 2): create_task принимается только с номером текущего хода. Стронг берёт
    его из метки в сообщении владельца — значит, и инструмент, и правила Стронга должны о ней знать."""
    soul = (ROOT / "hermes/SOUL.md").read_text(encoding="utf-8")
    mcp = (ROOT / "core/mcp_strong.py").read_text(encoding="utf-8")
    assert "[STRONG ход N]" in soul and "turn" in soul
    assert "def create_task(text: str, turn: int)" in mcp and '"turn": turn' in mcp
