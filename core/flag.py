"""Подписанный флаг «СТОП/ИДИ» с разрешениями по задаче и поколению запуска.

Формат файла flag.txt в ветке strong-flag (три строки):
    STRONG-FLAG v2
    {"exp":...,"iat":...,"repo":"...","seq":...,"state":"GO","tasks":{"T-0001":1}}
    <подпись Ed25519 в base64>

Подписывает только ядро (закрытый ключ — в каталоге состояния ядра, права 600).
Хуки проверяют подпись открытым ключом из ветки main (.strong/flag_pubkey.pem).

Правила:
- «ИДИ» живёт GO_TTL секунд, ядро переподписывает флаг каждые HEARTBEAT секунд;
- номер seq растёт; хук помнит наибольший виденный номер и не принимает меньший (повтор);
- работать может только сеанс, чья пара (задача, поколение) есть в tasks. После «СТОП» задачи
  снимаются, и «Продолжить» не оживляет старые сеансы: их задачи и поколения в tasks больше нет.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

HEADER = "STRONG-FLAG v2"
GO_TTL = 120
HEARTBEAT = 45
CLOCK_SKEW = 60


@dataclass
class Flag:
    state: str
    seq: int
    iat: int
    exp: int
    repo: str
    tasks: dict = field(default_factory=dict)


def generate_keypair() -> tuple[bytes, bytes]:
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
    public_pem = key.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    return private_pem, public_pem


def payload_bytes(flag: Flag) -> bytes:
    data = {"state": flag.state, "seq": flag.seq, "iat": flag.iat, "exp": flag.exp,
            "repo": flag.repo, "tasks": {k: int(v) for k, v in flag.tasks.items()}}
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def sign(private_pem: bytes, state: str, seq: int, repo: str, tasks: dict | None = None,
         now: int | None = None, ttl: int = GO_TTL) -> str:
    if state not in ("GO", "STOP"):
        raise ValueError("state должен быть GO или STOP")
    now = int(time.time()) if now is None else now
    flag = Flag(state=state, seq=seq, iat=now, exp=now + ttl, repo=repo,
                tasks={} if state == "STOP" else dict(tasks or {}))
    key = serialization.load_pem_private_key(private_pem, password=None)
    assert isinstance(key, Ed25519PrivateKey)
    payload = payload_bytes(flag)
    return f"{HEADER}\n{payload.decode()}\n{base64.b64encode(key.sign(payload)).decode()}\n"


def verify(public_pem: bytes, text: str, repo: str, now: int | None = None, min_seq: int = 0,
           task: str | None = None, gen: int | None = None) -> tuple[bool, str, Flag | None]:
    """(можно_работать, причина, флаг). Если task не задан — проверяется только «ИДИ» вообще."""
    now = int(time.time()) if now is None else now
    lines = text.strip().split("\n")
    if len(lines) != 3 or lines[0] != HEADER:
        return False, "неверный формат флага", None
    payload, signature = lines[1].encode(), lines[2]
    try:
        key = serialization.load_pem_public_key(public_pem)
        assert isinstance(key, Ed25519PublicKey)
        key.verify(base64.b64decode(signature, validate=True), payload)
    except Exception:
        return False, "подпись неверна", None
    try:
        d = json.loads(payload)
        flag = Flag(state=d["state"], seq=int(d["seq"]), iat=int(d["iat"]), exp=int(d["exp"]),
                    repo=d["repo"], tasks=dict(d["tasks"]))
    except Exception:
        return False, "повреждённое содержимое", None
    if payload_bytes(flag) != payload:
        return False, "содержимое не в каноническом виде", None
    if flag.repo != repo:
        return False, "флаг от другого репозитория", flag
    if flag.seq < min_seq:
        return False, "старый флаг (повтор)", flag
    if flag.iat > now + CLOCK_SKEW:
        return False, "флаг из будущего", flag
    if flag.state == "STOP":
        return False, "СТОП владельца", flag
    if flag.state != "GO":
        return False, "неизвестное состояние", flag
    if flag.exp <= now:
        return False, "разрешение истекло", flag
    if task is not None and flag.tasks.get(task) != gen:
        return False, "задача или поколение запуска не разрешены", flag
    return True, "ИДИ", flag
