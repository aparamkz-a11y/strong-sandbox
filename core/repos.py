"""Хранилища проектов (ПРОЕКТНЫЙ РЕЖИМ, PR (2)).

Список разрешённых хранилищ — в /etc/strong/core.env (STRONG_REPOS), не в коде и не от моделей:
- песочница (GITHUB_REPOSITORY) — всегда в списке, открытая, ключ github_token — как раньше;
- остальные — «владелец/имя:private[:имя ключа]»; ключ первого закрытого — github_token_private, у остальных —
  указанный в настройке (по умолчанию github_token_<имя>) — у каждого хранилища свой ключ;
- действующая CRM (STRONG_CRM_REPO) — только чтение, ключ github_token_crm_ro; отправка в неё запрещена кодом.

Ключ каждого хранилища передаётся git только для адреса этого хранилища (http.<адрес>.extraheader через
окружение процесса git, не в аргументах): ключ одного хранилища никогда не уходит в другое.
"""
from __future__ import annotations

import base64
import functools
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import settings as S

PLACEHOLDER = "STRONG-PLACEHOLDER"
CRM_TOKEN = "github_token_crm_ro"
NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Repo:
    name: str                  # владелец/имя
    visibility: str            # private | public — вид по списку; перед отправкой сверяется с API
    token_name: str            # имя ключа (файл systemd credentials; в тестах — переменная окружения)
    default: bool = False      # песочница: прежние копия, адрес и ключ
    read_only: bool = False    # CRM: только чтение

    @property
    def short(self) -> str:
        return self.name.split("/", 1)[1]

    @property
    def remote(self) -> str:
        if self.default:
            return S.GIT_REMOTE
        return S.GIT_REMOTE_TEMPLATE.replace("{repo}", self.name)

    @property
    def dir(self) -> Path:
        if self.default:
            return S.CORE_REPO_DIR
        return S.STATE / "repos" / self.name.replace("/", "__")

    def token(self) -> str:
        if self.default:
            return S.GITHUB_TOKEN
        value = S._cred(self.token_name, self.token_name.upper())
        return "" if value.startswith(PLACEHOLDER) else value

    def git_env(self) -> dict:
        """Окружение git для этого хранилища: ключ — только для его адреса. У песочницы ключ задан при запуске
        ядра (gitops.install_git_auth, тоже только для её адреса) — здесь ничего не добавляется."""
        token = "" if self.default else self.token()
        env = {"GIT_TERMINAL_PROMPT": "0"}
        if not token or not self.remote.startswith("https://github.com/"):
            return env
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        env.update({f"GIT_CONFIG_KEY_{n}": f"http.{self.remote}.extraheader",
                    f"GIT_CONFIG_VALUE_{n}": f"AUTHORIZATION: basic {basic}",
                    "GIT_CONFIG_COUNT": str(n + 1)})
        return env


def token_name(name: str) -> str:
    return "github_token_" + re.sub(r"[^a-z0-9]+", "_", name.split("/", 1)[-1].lower()).strip("_")


def default() -> Repo:
    return Repo(S.REPO, "public", "github_token", default=True)


def registry() -> dict[str, Repo]:
    """Разрешённые хранилища проектов: имя → Repo. Неверная запись в настройке пропускается."""
    out = {S.REPO: default()} if S.REPO else {}
    first_private = True
    for item in S.REPOS.split(","):
        parts = [x.strip() for x in item.strip().split(":")]
        name, vis = parts[0], (parts[1].lower() if len(parts) > 1 and parts[1] else "private")
        key = parts[2] if len(parts) > 2 else ""
        if not NAME_RE.fullmatch(name) or vis not in ("private", "public") or name == S.REPO or name in out:
            continue
        if S.CRM_REPO and name == S.CRM_REPO:          # CRM не может быть хранилищем проекта
            continue
        if key and not re.fullmatch(r"github_token_[a-z0-9_]{1,40}", key):
            continue
        if not key:
            key = "github_token_private" if vis == "private" and first_private else token_name(name)
        if vis == "private":
            first_private = False
        out[name] = Repo(name, vis, key)
    return out


def get(name: str | None) -> Repo | None:
    if not name:
        return None
    return registry().get(name)


def crm() -> Repo | None:
    if not S.CRM_REPO or not NAME_RE.fullmatch(S.CRM_REPO) or S.CRM_REPO == S.REPO:
        return None
    return Repo(S.CRM_REPO, "private", CRM_TOKEN, read_only=True)


def private_repos() -> list[Repo]:
    return [r for r in registry().values() if r.visibility == "private"]


@functools.lru_cache(maxsize=1)
def tokens() -> tuple[str, ...]:
    """Все ключи хранилищ — для вычёркивания из журналов (ключи читаются один раз при запуске ядра)."""
    out = [r.token() for r in registry().values()]
    c = crm()
    if c:
        out.append(c.token())
    return tuple(t for t in out if t)
