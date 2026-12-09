"""Прокси выхода в сеть для ролей STRONG (ЗАПУСК-1). Только стандартная библиотека.

Работает от отдельного пользователя strong-proxy. У каждой роли свой порт на 127.0.0.1, и nftables
пускает пользователя роли только на его порт. Прокси принимает только CONNECT к хостам из списка
своего порта и только на порт 443; IP-адреса, локальные и частные сети — отказ. Шифрование
сквозное: прокси не видит содержимого, только имя хоста.

Каждое решение — одна строка в журнале (journald): время, роль, хост, разрешено/запрещено, байты.
Так считаются «попытки отправки наружу» в самопроверке.

Конфигурация — JSON (файл root): {"ports": [{"port": 3128, "role": "exec", "allow": ["api.anthropic.com"]}]}
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import sys
import time

HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
IDLE_SEC = 600


def log(role: str, host: str, decision: str, extra: str = "") -> None:
    print(json.dumps({"ts": int(time.time()), "role": role, "host": host[:200], "decision": decision,
                      "extra": extra}, ensure_ascii=False), flush=True)


def allowed(host: str, allow: list[str]) -> bool:
    for a in allow:
        if a.startswith("*.") and host.endswith(a[1:]) and host != a[2:]:
            return True
        if host == a:
            return True
    return False


async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter, counter: list[int]) -> None:
    try:
        while True:
            data = await asyncio.wait_for(r.read(65536), IDLE_SEC)
            if not data:
                break
            counter[0] += len(data)
            w.write(data)
            await w.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass


def public_ip(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    return a.is_global and not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
                                or a.is_reserved or a.is_unspecified)


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, role: str, allow: list[str]) -> None:
    host = "?"
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    line = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    parts = line.split()
    if len(parts) != 3 or parts[0].upper() != "CONNECT":
        log(role, parts[1] if len(parts) > 1 else "?", "запрещено", "не CONNECT")
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    target = parts[1].lower()
    host, _, port = target.rpartition(":")
    if not host or port != "443" or not HOST_RE.match(host) or not allowed(host, allow):
        log(role, target, "запрещено", "не в списке")
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ips = [i[4][0] for i in infos if public_ip(i[4][0])]
        if not ips:
            raise OSError("нет публичного адреса")
        up_r, up_w = await connect_first(ips, 443)
    except (OSError, asyncio.TimeoutError) as e:
        log(role, host, "ошибка", type(e).__name__)
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    await writer.drain()
    sent, received = [0], [0]
    await asyncio.gather(_pipe(reader, up_w, sent), _pipe(up_r, writer, received))
    log(role, host, "разрешено", f"отправлено {sent[0]} Б, получено {received[0]} Б")


def order_ips(ips: list[str]) -> list[str]:
    """Сначала IPv4, затем IPv6: у сервера IPv6 бывает «чёрной дырой» (соединение не отвечает),
    и одна такая попытка раньше съедала весь срок соединения."""
    v4 = [i for i in ips if ":" not in i]
    return v4 + [i for i in ips if ":" in i]


async def connect_first(ips: list[str], port: int, per_try: float = 4, total: float = 20):
    """Подключение к первому отвечающему из проверенных адресов (имя заново не разрешается)."""
    deadline = time.monotonic() + total
    last: BaseException = OSError("нет адресов")
    for ip in order_ips(ips):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            return await asyncio.wait_for(asyncio.open_connection(ip, port), min(per_try, left))
        except (OSError, asyncio.TimeoutError) as e:
            last = e
    raise last


async def main(config_path: str) -> None:
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)
    servers = []
    for p in cfg["ports"]:
        role, allow = str(p["role"]), [str(h).lower() for h in p["allow"]]
        servers.append(await asyncio.start_server(
            lambda r, w, role=role, allow=allow: handle(r, w, role, allow), "127.0.0.1", int(p["port"]),
            limit=16384))
        log(role, f"127.0.0.1:{p['port']}", "слушаю", ",".join(allow))
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
