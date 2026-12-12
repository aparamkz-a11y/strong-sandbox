"""Внешние вызовы ядра: Telegram, Hermes, GitHub, запуск облачной задачи Claude Code."""
from __future__ import annotations

import base64
import re
import time
from dataclasses import dataclass

import requests


class TelegramError(Exception):
    """Ошибка Telegram без адреса запроса: в адресе Bot API лежит токен бота, в журналы он попасть не должен."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Telegram:
    """Ядро — единственный получатель сообщений бота (getUpdates). Hermes к Telegram не подключён."""

    def __init__(self, token: str, base: str, file_base: str | None = None):
        self._base = f"{base}/bot{token}"
        self._file_base = f"{file_base or base + '/file'}/bot{token}"

    def _call(self, method: str, http: str, timeout: int, **kw) -> dict:
        try:
            r = requests.request(http, f"{self._base}/{method}", timeout=timeout, **kw)
        except requests.RequestException as e:
            raise TelegramError(f"Telegram {method}: сеть ({type(e).__name__})") from None
        if r.status_code != 200:
            raise TelegramError(f"Telegram {method}: ответ {r.status_code}", r.status_code) from None
        try:
            data = r.json()
        except ValueError:
            raise TelegramError(f"Telegram {method}: ответ не JSON") from None
        if not data.get("ok"):
            raise TelegramError(f"Telegram {method}: ok=false")
        return data

    def get_updates(self, offset: int, timeout: int = 25, callbacks: bool = False) -> list[dict]:
        allowed = '["message","callback_query"]' if callbacks else '["message"]'
        return self._call("getUpdates", "GET", timeout + 10,
                          params={"offset": offset, "timeout": timeout, "allowed_updates": allowed})["result"]

    def send(self, chat_id: int, text: str, buttons: list | None = None) -> int | None:
        """buttons — ряды кнопок [(надпись, данные)], крепятся к последней части сообщения.
        Возвращает номер последнего отправленного сообщения (или None)."""
        parts = [text[i:i + 3900] for i in range(0, max(len(text), 1), 3900)]  # лимит Telegram — 4096
        mid = None
        for n, part in enumerate(parts):
            body = {"chat_id": chat_id, "text": part, "disable_web_page_preview": True}
            if buttons and n == len(parts) - 1:
                body["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                                            for row in buttons]}
            res = self._call("sendMessage", "POST", 30, json=body).get("result")
            mid = res.get("message_id") if isinstance(res, dict) else None
        return mid

    def send_document(self, chat_id: int, filename: str, data: bytes, caption: str = "") -> None:
        """Файл результата владельцу (до 50 МБ — потолок Telegram для ботов)."""
        self._call("sendDocument", "POST", 120, data={"chat_id": str(chat_id), "caption": caption[:1000]},
                   files={"document": (filename, data)})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", "POST", 15, json={"callback_query_id": callback_id, "text": text[:180]})

    def download(self, file_id: str, max_bytes: int) -> bytes:
        """Файл из Telegram (голосовое сообщение, документ, фото). Ошибки — без адреса: в нём токен бота."""
        info = self._call("getFile", "GET", 30, params={"file_id": file_id})["result"]
        if int(info.get("file_size") or 0) > max_bytes:
            raise TelegramError("Telegram getFile: файл слишком большой")
        path = str(info.get("file_path") or "")
        if not path or ".." in path or path.startswith("/"):
            raise TelegramError("Telegram getFile: нет пути файла")
        try:
            r = requests.get(f"{self._file_base}/{path}", timeout=60, stream=True)
            data = r.raw.read(max_bytes + 1, decode_content=True)
        except requests.RequestException as e:
            raise TelegramError(f"Telegram file: сеть ({type(e).__name__})") from None
        if r.status_code != 200 or len(data) > max_bytes:
            raise TelegramError(f"Telegram file: ответ {r.status_code}", r.status_code)
        return data


BOT_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")


def redact(text: str, secrets: list[str]) -> str:
    """Убрать секреты из текста перед записью в журнал."""
    text = BOT_TOKEN_RE.sub("[токен скрыт]", str(text))
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[секрет скрыт]")
    return text


class HermesUnavailable(Exception):
    def __init__(self, reason: str, retry_at: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class Hermes:
    def __init__(self, url: str, key: str):
        self.url, self.key = url, key

    def session_model(self, session_id: str) -> str | None:
        """Настоящая модель сеанса Hermes. В ответе /v1/chat/completions поле model — псевдоним
        (hermes-agent); настоящая модель записана в сеансе: GET /api/sessions/{id} → session.model.
        Любой сбой — None: ответ владельцу из-за справочного запроса не теряется."""
        if not SESSION_ID_RE.fullmatch(session_id or ""):
            return None
        try:
            r = requests.get(f"{self.url}/api/sessions/{session_id}",
                             headers={"Authorization": f"Bearer {self.key}"}, timeout=10)
            if r.status_code != 200:
                return None
            model = (r.json().get("session") or {}).get("model")
        except (requests.RequestException, ValueError, AttributeError):
            return None
        return model.strip()[:100] if isinstance(model, str) and model.strip() else None

    def chat(self, messages: list[dict]) -> tuple[str, str, bool]:
        """(текст, модель, модель_настоящая). Если настоящую модель узнать не удалось —
        возвращается псевдоним из ответа и False."""
        try:
            r = requests.post(f"{self.url}/v1/chat/completions",
                              headers={"Authorization": f"Bearer {self.key}",
                                       "X-Hermes-Session-Key": "strong-owner"},
                              json={"model": "hermes-agent", "messages": messages}, timeout=300)
        except requests.RequestException as e:
            raise HermesUnavailable(f"Hermes не отвечает: {type(e).__name__}")
        if r.status_code == 429:
            retry = r.headers.get("Retry-After")
            retry_at = int(time.time()) + int(retry) if retry and retry.isdigit() else None
            raise HermesUnavailable("лимит подписки ChatGPT", retry_at)
        if r.status_code >= 400:
            text = r.text[:300].lower()
            if "usage_limit" in text or "rate limit" in text:
                raise HermesUnavailable("лимит подписки ChatGPT")
            raise HermesUnavailable(f"Hermes вернул ошибку {r.status_code}")
        # Hermes сообщает об ошибке модели внутри ответа 200: finish_reason=error, hermes.failed=true
        try:
            data = r.json()
            meta = data.get("hermes") or {}
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise HermesUnavailable("непонятный ответ Hermes")
        if meta.get("failed") or choice.get("finish_reason") == "error":
            err = (str(meta.get("error", "")) + " " + text).lower()
            if any(k in err for k in ("usage_limit", "429", "rate limit", "rate_limit", "quota")):
                raise HermesUnavailable("лимит подписки ChatGPT")
            raise HermesUnavailable("модель не ответила")
        real = self.session_model(r.headers.get("X-Hermes-Session-Id", "").strip())
        return text.strip(), real or str(data.get("model", "")), bool(real)


class GitHub:
    def __init__(self, token: str, repo: str, base: str):
        self.repo, self.base = repo, base
        self.h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                  "X-GitHub-Api-Version": "2022-11-28"}

    def _get(self, path: str, **params):
        return requests.get(f"{self.base}/repos/{self.repo}{path}", headers=self.h, params=params, timeout=30)

    def ref_exists(self, branch: str) -> bool:
        r = self._get(f"/git/ref/heads/{branch}")
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True

    def get_file(self, branch: str, path: str) -> str | None:
        r = self._get(f"/contents/{path}", ref=branch)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return base64.b64decode(r.json()["content"]).decode()

    def find_pr(self, head_branch: str) -> str | None:
        owner = self.repo.split("/")[0]
        r = self._get("/pulls", head=f"{owner}:{head_branch}", state="all")
        r.raise_for_status()
        prs = r.json()
        return prs[0]["html_url"] if prs else None

    def create_pr(self, head_branch: str, title: str, body: str) -> str:
        r = requests.post(f"{self.base}/repos/{self.repo}/pulls", headers=self.h, timeout=30,
                          json={"head": head_branch, "base": "main", "title": title, "body": body})
        r.raise_for_status()
        return r.json()["html_url"]


@dataclass
class FireResult:
    kind: str           # "ok" | "rejected" | "unknown"
    detail: str
    session_url: str | None = None
    status: int | None = None


def fire(url: str, token: str, text: str) -> FireResult:
    """Запуск облачной задачи. Неизвестный исход (таймаут, обрыв, 5xx) — НЕ повод повторять вслепую."""
    try:
        r = requests.post(url, timeout=60, json={"text": text}, headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "experimental-cc-routine-2026-04-01",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json"})
    except requests.ConnectionError as e:
        # Запрос мог дойти до сервера до обрыва — исход неизвестен.
        return FireResult("unknown", f"обрыв связи: {type(e).__name__}")
    except requests.Timeout:
        return FireResult("unknown", "таймаут ответа")
    if 200 <= r.status_code < 300:
        try:
            data = r.json()
            return FireResult("ok", "запущено", data.get("claude_code_session_url"), r.status_code)
        except ValueError:
            return FireResult("unknown", "ответ 2xx без тела", status=r.status_code)
    if r.status_code >= 500:
        return FireResult("unknown", f"ошибка сервера {r.status_code}", status=r.status_code)
    return FireResult("rejected", f"отказ {r.status_code}: {r.text[:200]}", status=r.status_code)
