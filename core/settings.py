"""Настройки ядра.

Два режима (STRONG_MODE):
- cloud  — этап А: исполнитель — облачная задача Claude Code; секреты из окружения (Codespaces).
           Режим по умолчанию: старые данные, тесты и сценарии работают как раньше.
- launch — ЗАПУСК-1: сервер STRONG, роли — отдельные пользователи Linux и юниты systemd;
           секреты ядро получает от systemd (LoadCredential → $CREDENTIALS_DIRECTORY), а не из окружения.

Модели и потолки — настройкой (окружение юнита из /etc/strong/core.env), не кодом.
"""
from __future__ import annotations

import os
from pathlib import Path

MODE = os.environ.get("STRONG_MODE", "cloud")
LAUNCH = MODE == "launch"

STATE = Path(os.environ.get("STRONG_STATE", Path.home() / ".strong-local"))
DB_PATH = STATE / "core.sqlite"
DBOS_PATH = STATE / "dbos.sqlite"
FLAG_REPO_DIR = STATE / "flagrepo"
PAIR_CODE_FILE = STATE / "pair_code"
LOG_FILE = STATE / "core.log"
CRED_DIR = Path(os.environ["CREDENTIALS_DIRECTORY"]) if os.environ.get("CREDENTIALS_DIRECTORY") else None


def _secret_path(name: str, default: Path) -> Path:
    """Секретный файл: из каталога systemd credentials, если он есть и в нём есть такой файл."""
    if CRED_DIR and (CRED_DIR / name).exists():
        return CRED_DIR / name
    return default


def _cred(name: str, env: str) -> str:
    if CRED_DIR and (CRED_DIR / name).exists():
        return (CRED_DIR / name).read_text().strip()
    return os.environ.get(env, "")


FLAG_PRIVATE = _secret_path("flag_private.pem", STATE / "flag_private.pem")
CORE_KEY_FILE = _secret_path("core_api_key", STATE / "core_api_key")      # инструменты Стронга (MCP) → ядро
HERMES_KEY_FILE = _secret_path("hermes_api_key", STATE / "hermes_api_key")  # ядро → API Hermes

REPO = os.environ.get("GITHUB_REPOSITORY", "")            # owner/name
GITHUB_TOKEN = _cred("github_token", "GITHUB_TOKEN")
GITHUB_API = os.environ.get("STRONG_GITHUB_API", "https://api.github.com")
GIT_REMOTE = os.environ.get("STRONG_GIT_REMOTE", f"https://github.com/{REPO}.git")
# ПРОЕКТНЫЙ РЕЖИМ, PR (2): список разрешённых хранилищ проектов — «владелец/имя:private» через запятую
# (/etc/strong/core.env). Хранилище GITHUB_REPOSITORY (песочница) — всегда в списке, открытое.
REPOS = os.environ.get("STRONG_REPOS", "")
CRM_REPO = os.environ.get("STRONG_CRM_REPO", "")           # действующая CRM: только чтение
# Другие системы владельца, части которых не копируются из CRM (имена через запятую) — только в настройке сервера,
# не в коде: открытое хранилище не должно знать их названий.
IMPORT_EXCLUDE = [w.strip() for w in os.environ.get("STRONG_IMPORT_EXCLUDE", "").split(",") if w.strip()]
# Адрес git остальных хранилищ ({repo} — владелец/имя). В тестах — путь к локальному «GitHub».
GIT_REMOTE_TEMPLATE = os.environ.get("STRONG_GIT_REMOTE_TEMPLATE", "https://github.com/{repo}.git")

TELEGRAM_TOKEN = _cred("telegram_token", "TELEGRAM_BOT_TOKEN")
TELEGRAM_API = os.environ.get("STRONG_TELEGRAM_API", "https://api.telegram.org")
TELEGRAM_FILE_API = os.environ.get("STRONG_TELEGRAM_FILE_API", f"{TELEGRAM_API}/file")

EXECUTOR_URL = os.environ.get("STRONG_EXECUTOR_URL", "")
EXECUTOR_TOKEN = os.environ.get("STRONG_EXECUTOR_TOKEN", "")

HERMES_URL = os.environ.get("STRONG_HERMES_URL", "http://127.0.0.1:8642")
CORE_HTTP_PORT = int(os.environ.get("STRONG_CORE_PORT", "8650"))


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


# Суточные лимиты. Сутки — по Астане. Значения задаются в /etc/strong/core.env по решению владельца;
# неверное значение — значение по умолчанию.
MAX_TASKS_PER_DAY = _int("STRONG_MAX_TASKS_PER_DAY", 6)
MAX_FIRES_PER_DAY = _int("STRONG_MAX_FIRES_PER_DAY", 10)                # запуски исполнителя с учётом повторов
MAX_MODEL_CALLS_PER_DAY = _int("STRONG_MAX_MODEL_CALLS_PER_DAY", 200)   # обращения ядра к модели (Hermes)
PAIR_TTL_SEC = 15 * 60          # срок действия кода сопряжения
PAIR_MAX_FAILURES = 5           # после стольких неверных кодов сопряжение блокируется
CLAIM_WAIT_SEC = int(os.environ.get("STRONG_CLAIM_WAIT_SEC", 15 * 60))
RESULT_WAIT_SEC = int(os.environ.get("STRONG_RESULT_WAIT_SEC", 60 * 60))
POLL_SEC = int(os.environ.get("STRONG_POLL_SEC", 30))
TG_LONGPOLL_SEC = int(os.environ.get("STRONG_TG_LONGPOLL_SEC", 25))
HISTORY_TURNS = 20


# ---------------------------------------------------------------- ЗАПУСК-1 (режим launch)
# Модели ролей. Пустая модель архитектора GPT — модель Codex по умолчанию для подписки.
MODEL_EXEC = os.environ.get("STRONG_MODEL_EXEC", "sonnet")
MODEL_ARCH_CLAUDE = os.environ.get("STRONG_MODEL_ARCH_CLAUDE", "opus")
MODEL_ARCH_GPT = os.environ.get("STRONG_MODEL_ARCH_GPT", "")

# Потолки (решение исполнителя ЗАПУСК-1, записано в отчёте). Значения задаются в /etc/strong/core.env по решению владельца.
MAX_ARCH_CALLS_PER_DAY = _int("STRONG_MAX_ARCH_CALLS_PER_DAY", 60)   # обращения к архитекторам
MAX_ARCH_CALLS_PER_TASK = _int("STRONG_MAX_ARCH_CALLS_PER_TASK", 16)
COUNCIL_ROUNDS = 2              # раунды совета (решение владельца)
REWORK_ROUNDS = 2               # круги доработки (решение владельца)
APPROVAL_WAIT_SEC = _int("STRONG_APPROVAL_WAIT_SEC", 24 * 3600)
ARCH_TIMEOUT_SEC = _int("STRONG_ARCH_TIMEOUT_SEC", 15 * 60)
EXEC_TIMEOUT_SEC = _int("STRONG_EXEC_TIMEOUT_SEC", 40 * 60)
VOICE_TIMEOUT_SEC = _int("STRONG_VOICE_TIMEOUT_SEC", 5 * 60)
VOICE_MAX_SEC = 300             # голосовые длиннее 5 минут не расшифровываются
CI_WAIT_SEC = _int("STRONG_CI_WAIT_SEC", 15 * 60)
LIMIT_WAIT_SEC = _int("STRONG_LIMIT_WAIT_SEC", 30 * 60)   # шаг ожидания сброса лимита подписки
LIMIT_MAX_WAIT_SEC = _int("STRONG_LIMIT_MAX_WAIT_SEC", 26 * 3600)

# ДОСТРОЙКА-1: разведчик (поиск в интернете через Codex на подписке ChatGPT Plus) и вид задачи «исследование».
# Включает strong-secrets scout после входа разведчика (STRONG_SCOUT=1); до этого совет вид «research» не предлагает.
SCOUT = os.environ.get("STRONG_SCOUT", "") == "1"
SCOUT_TIMEOUT_SEC = _int("STRONG_SCOUT_TIMEOUT_SEC", 15 * 60)
MAX_RESEARCH_PER_DAY = _int("STRONG_MAX_RESEARCH_PER_DAY", 10)     # «исследование» без кнопки (мандат v2) — в сутки

# Пути, которые исполнитель может менять по умолчанию; и пути, которые не разрешаются никогда.
DEFAULT_ALLOWED = ("sandbox/", "tests/sandbox/", "strong-report/")
FORBIDDEN = (".claude/", ".github/", ".strong/", "core/", "bin/", "hermes/", "routines/", "install/",
             "voice/", "office/", ".devcontainer/")

# Как ядро запускает роли: «systemd» на сервере; в тестах — адрес поддельного запускателя.
RUNNER = os.environ.get("STRONG_RUNNER", "systemd")
JOBS_DIR = Path(os.environ.get("STRONG_JOBS_DIR", "/var/lib/strong/jobs"))
OUT_DIR = Path(os.environ.get("STRONG_OUT_DIR", "/var/lib/strong/out"))
LOCAL_FLAG = Path(os.environ["STRONG_LOCAL_FLAG"]) if os.environ.get("STRONG_LOCAL_FLAG") else None
CORE_REPO_DIR = STATE / "repo"
# Вид задачи «работа» (ЗАПУСК УПРАВЛЯЮЩЕГО, часть 1): файлы владельца из Telegram и файлы результата.
# Хранятся только в закрытой папке ядра; пути в GitHub у «работы» нет.
FILES_DIR = STATE / "files"                 # вложения: files/<номер сообщения>/<имя>
WORK_DIR = STATE / "work"                   # результаты: work/<задача>/v<запуск>/<имя>
MAX_ATTACH_BYTES = 20 * 1024 * 1024         # потолок Telegram для загрузки ботом
WORK_RESULT_EXT = (".xlsx", ".docx", ".pdf", ".md")
WORK_MAX_FILE = 20 * 1024 * 1024
WORK_MAX_TOTAL = 50 * 1024 * 1024
WORK_MAX_RESULTS = 10
FILES_WAIT_SEC = _int("STRONG_FILES_WAIT_SEC", 600)   # ответ на «Взять файл … в эту задачу?» — до 10 минут
WATCHDOG_DELAY = _int("STRONG_WATCHDOG_DELAY", 60)    # сторож процессов — через минуту после запуска ядра
ATTACH_PENDING_SEC = 24 * 3600              # файл без задачи прикрепляется к задаче, поставленной в течение суток
RENDER_TIMEOUT_SEC = _int("STRONG_RENDER_TIMEOUT_SEC", 5 * 60)
OFFICE_PYTHON = os.environ.get("STRONG_OFFICE_PYTHON", "/opt/strong/office-venv/bin/python")
# Слова, которых не должно быть в GitHub (имя владельца и т. п.). Только в настройке сервера, не в коде.
PRIVATE_WORDS = [w.strip() for w in os.environ.get("STRONG_PRIVATE_WORDS", "").split(",") if w.strip()]


def read_secret_file(path: Path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""

# ---------------------------------------------------------------- ПРОЕКТНЫЙ РЕЖИМ
PROJECT_SLOTS = _int("STRONG_PROJECT_SLOTS", 3)                    # задач проекта одновременно (слоты исполнителей)
DAILY = os.environ.get("STRONG_DAILY", "1") != "0"     # сводка в 09:00 и копия знаний (в тестах выключено)
PROJECT_MAX_TASKS_PER_DAY = _int("STRONG_PROJECT_MAX_TASKS_PER_DAY", 15)   # внутри общих потолков
PROJECT_MAX_FIRES_PER_DAY = _int("STRONG_PROJECT_MAX_FIRES_PER_DAY", 40)
PROJECT_MAX_ARCH_PER_DAY = _int("STRONG_PROJECT_MAX_ARCH_PER_DAY", 150)
PROJECT_CLAUDE_SHARE = _int("STRONG_PROJECT_CLAUDE_SHARE", 20)     # % недели Claude на проект по умолчанию
PROJECT_POLL_SEC = _int("STRONG_PROJECT_POLL_SEC", 20)
STAGE_REVIEW_ROUNDS = 2
STAGE_PREFIX = "stage/"                                            # ветки этапов; ядро не пишет в main никогда

