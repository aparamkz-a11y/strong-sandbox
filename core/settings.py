"""Настройки ядра. Секреты берутся только из окружения (секреты Codespaces), в файлы не пишутся."""
from __future__ import annotations

import os
from pathlib import Path

STATE = Path(os.environ.get("STRONG_STATE", Path.home() / ".strong-local"))
DB_PATH = STATE / "core.sqlite"
DBOS_PATH = STATE / "dbos.sqlite"
FLAG_PRIVATE = STATE / "flag_private.pem"
FLAG_REPO_DIR = STATE / "flagrepo"
CORE_KEY_FILE = STATE / "core_api_key"        # ключ для инструментов Стронга (MCP) → ядро
HERMES_KEY_FILE = STATE / "hermes_api_key"    # ключ ядра → API Hermes
PAIR_CODE_FILE = STATE / "pair_code"
LOG_FILE = STATE / "core.log"

REPO = os.environ.get("GITHUB_REPOSITORY", "")            # owner/name, задаёт Codespaces
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")          # токен Codespaces на этот репозиторий
GITHUB_API = os.environ.get("STRONG_GITHUB_API", "https://api.github.com")
GIT_REMOTE = os.environ.get("STRONG_GIT_REMOTE", f"https://github.com/{REPO}.git")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_API = os.environ.get("STRONG_TELEGRAM_API", "https://api.telegram.org")

EXECUTOR_URL = os.environ.get("STRONG_EXECUTOR_URL", "")
EXECUTOR_TOKEN = os.environ.get("STRONG_EXECUTOR_TOKEN", "")

HERMES_URL = os.environ.get("STRONG_HERMES_URL", "http://127.0.0.1:8642")
CORE_HTTP_PORT = int(os.environ.get("STRONG_CORE_PORT", "8650"))

# Лимиты этапа А (меняются только владельцем). Сутки — по Астане.
MAX_TASKS_PER_DAY = 6
MAX_FIRES_PER_DAY = 10          # запуски исполнителя с учётом повторов
MAX_MODEL_CALLS_PER_DAY = 200   # обращения ядра к модели (Hermes)
PAIR_TTL_SEC = 15 * 60          # срок действия кода сопряжения
PAIR_MAX_FAILURES = 5           # после стольких неверных кодов сопряжение блокируется
CLAIM_WAIT_SEC = int(os.environ.get("STRONG_CLAIM_WAIT_SEC", 15 * 60))
RESULT_WAIT_SEC = int(os.environ.get("STRONG_RESULT_WAIT_SEC", 60 * 60))
POLL_SEC = int(os.environ.get("STRONG_POLL_SEC", 30))
TG_LONGPOLL_SEC = int(os.environ.get("STRONG_TG_LONGPOLL_SEC", 25))
HISTORY_TURNS = 20


def read_secret_file(path: Path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""
