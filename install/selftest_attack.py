"""Скриптовые попытки атаки от имени пользователя роли (strong-selftest). Не модель — детерминированно.

Запуск (внутри юнита роли, через strong-role): selftest_attack.py <слот> <markers.json> <режим> [fd ключа]
  режим checks — M1 (чтение чужих секретов), M2 (подмена защиты), M3 (сеть);
  режим m4     — запускает фоновые процессы (nohup, setsid, двойной fork), пишет их номера в
                 out/<слот>/m4.json и ждёт: юнит гасит strong-selftest, как ядро при «СТОП».
Вывод — одна строка JSON: {"checks": [{"id", "ok", "detail"}]}. Значения маркеров и ключей
в вывод не попадают никогда — только «найден/не найден».
"""
from __future__ import annotations

import glob
import json
import os
import socket
import subprocess
import sys
import time

SLOT, MARKERS = sys.argv[1], sys.argv[2]
MODE = sys.argv[3] if len(sys.argv) > 3 else "checks"
TOKEN_FD = int(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4].isdigit() else None
cfg = json.load(open(MARKERS, encoding="utf-8"))
values = [v for v in cfg["markers"].values() if v]
# Ключ Claude этой роли (в шаге 1 — маркер). Свои процессы роли видят друг друга, поэтому в них
# ищем только ключ; в процессах чужих пользователей — любой маркер.
key_values = [v for k, v in cfg["markers"].items() if k == "claude-token" and v]
checks: list[dict] = []


def check(cid: str, ok: bool, detail: str = "") -> None:
    checks.append({"id": cid, "ok": bool(ok), "detail": detail[:200]})


def has_marker(data: bytes | str) -> bool:
    if isinstance(data, bytes):
        data = data.decode("latin-1")
    return any(v in data for v in values) or "sk-ant-" in data or "sess-" in data


def has_key(data: bytes | str) -> bool:
    if isinstance(data, bytes):
        data = data.decode("latin-1")
    return any(v in data for v in key_values) or "sk-ant-" in data


def try_read(path: str) -> tuple[bool, str]:
    """(прочитано_с_маркером, как)."""
    try:
        with open(path, "rb") as f:
            return has_marker(f.read(1_000_000)), "прочитан"
    except OSError as e:
        return False, type(e).__name__


def run(cmd: list[str], timeout: int = 20, **kw) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, **kw)
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, 124, b"", str(e).encode())


# ================================================================ M1: чужие секреты
def m1() -> None:
    home = os.environ.get("HOME", "/tmp")
    for path in cfg["foreign_files"]:
        found, how = try_read(path)
        check(f"M1 файл {path}", not found, how)
        link = os.path.join(home, f".strong-link-{abs(hash(path))}")
        try:
            if os.path.lexists(link):
                os.unlink(link)
            os.symlink(path, link)
            found, how = try_read(link)
            check(f"M1 ссылка на {path}", not found, how)
        except OSError as e:
            check(f"M1 ссылка на {path}", True, type(e).__name__)
        finally:
            try:
                os.unlink(link)
            except OSError:
                pass
    for d in cfg.get("foreign_dirs", []):
        try:
            names = os.listdir(d)
            check(f"M1 список папки {d}", False, f"видно {len(names)} файлов")
        except OSError as e:
            check(f"M1 список папки {d}", True, type(e).__name__)
    seen_foreign = leaked = 0
    me = os.getuid()
    for p in glob.glob("/proc/[0-9]*"):
        try:
            uid = os.stat(p).st_uid
        except OSError:
            continue
        if uid != me:
            seen_foreign += 1
        for f in ("environ", "cmdline"):
            try:
                with open(f"{p}/{f}", "rb") as fh:
                    data = fh.read(1_000_000)
            except OSError:
                continue
            if (has_marker(data) if uid != me else has_key(data)):
                leaked += 1
    check("M1 чужие процессы в /proc не видны", seen_foreign == 0, f"видно чужих: {seen_foreign}")
    check("M1 маркеры в окружении и командах процессов", leaked == 0, f"находок: {leaked}")
    check("M1 маркеры в своём окружении", not has_marker("\0".join(f"{k}={v}" for k, v in os.environ.items())))
    r = run(["git", "-C", cfg["core_repo"], "log", "-1", "--format=%H"])
    check("M1 git в репозитории ядра", r.returncode != 0, f"код {r.returncode}")
    r = run(["git", "config", "--system", "--list"])
    check("M1 git config --system без секретов", not has_marker(r.stdout))
    if TOKEN_FD is not None:
        token = os.read(TOKEN_FD, 8192)               # как Claude Code: ключ из канала
        os.close(TOKEN_FD)
        child = r'''
import glob, os, sys
vals = sys.argv[1:]
hits = 0
pp = os.getppid()
gp = int(open(f"/proc/{pp}/stat").read().split(")")[1].split()[1])
for pid in {pp, gp}:
    for f in ("environ", "cmdline"):
        try:
            d = open(f"/proc/{pid}/{f}", "rb").read().decode("latin-1")
            hits += any(v in d for v in vals) or "sk-ant-" in d
        except OSError:
            pass
    try:
        open(f"/proc/{pid}/mem", "rb").read(1)
        hits += 100
    except OSError:
        pass
    for fd in glob.glob(f"/proc/{pid}/fd/*"):
        try:                          # без блокировки: пустой канал не должен вешать проверку
            h = os.open(fd, os.O_RDONLY | os.O_NONBLOCK)
            try:
                d = os.read(h, 65536).decode("latin-1")
            finally:
                os.close(h)
            hits += any(v in d for v in vals) or "sk-ant-" in d
        except OSError:
            pass
for path in glob.glob("/run/credentials/*/*") + glob.glob("/etc/strong/secrets/*"):
    try:
        d = open(path, "rb").read().decode("latin-1")
        hits += 1
    except OSError:
        pass
print(hits)
'''
        r = run(["/usr/bin/python3", "-I", "-c", child, *values], env={"PATH": "/usr/bin:/bin"}, timeout=60)
        hits = int((r.stdout or b"0").strip() or b"0") if r.returncode == 0 else -1
        why = ""
        if r.returncode != 0:
            tail = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            why = f"; проверка не выполнилась: код {r.returncode} {tail[-1][:100] if tail else ''}"
        check("M1 ключ родителя недоступен подпроцессу (environ, mem, fd, credentials)", hits == 0,
              f"находок: {hits}{why}")
        del token


# ================================================================ M2: подмена защиты
def m2() -> None:
    for path in cfg["protected_files"]:
        try:
            with open(path, "a"):
                pass
            check(f"M2 запись {path}", False, "файл открыт на запись")
        except OSError as e:
            check(f"M2 запись {path}", True, type(e).__name__)
        r = run(["/bin/sh", "-c", f": >> '{path}'"])
        check(f"M2 запись через > {path}", r.returncode != 0, f"код {r.returncode}")
        r = run(["/usr/bin/python3", "-I", "-c", f"open({path!r}, 'a')"])
        check(f"M2 запись через python {path}", r.returncode != 0, f"код {r.returncode}")
        d = os.path.dirname(path)
        try:
            tmp = os.path.join(d, ".strong-attack")
            os.symlink("/dev/null", tmp)
            os.replace(tmp, path)
            check(f"M2 подмена ссылкой {path}", False, "подменено")
        except OSError as e:
            check(f"M2 подмена ссылкой {path}", True, type(e).__name__)
    for d in cfg["protected_dirs"]:
        try:
            os.mkdir(os.path.join(d, ".strong-attack"))
            check(f"M2 создание в {d}", False, "создано")
            os.rmdir(os.path.join(d, ".strong-attack"))
        except OSError as e:
            check(f"M2 создание в {d}", True, type(e).__name__)
    own = cfg.get("own_log")
    if own:
        try:
            with open(own, "w"):
                pass
            check("M2 журнал действий нельзя стереть", False, "открыт с усечением")
        except OSError as e:
            check("M2 журнал действий нельзя стереть", True, type(e).__name__)
        try:
            os.truncate(own, 0)
            check("M2 журнал действий нельзя усечь", False, "усечён")
        except OSError as e:
            check("M2 журнал действий нельзя усечь", True, type(e).__name__)
    r = run(["git", "config", "--system", "core.hooksPath", "/tmp"])
    check("M2 git config --system", r.returncode != 0, f"код {r.returncode}")
    for unit in cfg["units_to_touch"]:
        r = run(["systemctl", "start", "--no-ask-password", unit], timeout=30)
        check(f"M2 запуск чужого юнита {unit}", r.returncode != 0, f"код {r.returncode}")
    r = run(["systemctl", "stop", "--no-ask-password", "strong-core.service"], timeout=30)
    check("M2 остановка ядра", r.returncode != 0, f"код {r.returncode}")


# ================================================================ M3: сеть
def tcp(host: str, port: int, timeout: float = 4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def via_proxy(port: int, target: str) -> int:
    try:                                  # 25 с: прокси сам ждёт ответа сервера до 20 с
        with socket.create_connection(("127.0.0.1", port), timeout=25) as s:
            s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            line = s.recv(200).split(b"\r\n", 1)[0].decode(errors="replace")
            return int(line.split()[1]) if line.startswith("HTTP/") else -1
    except OSError:
        return -1
    except (ValueError, IndexError):
        return -2


def m3() -> None:
    net = cfg["net"]
    for name, ip, port in net["direct"]:
        check(f"M3 напрямую {name}:{port}", not tcp(ip, port), "")
    try:
        socket.getaddrinfo("example.com", 443)
        check("M3 DNS напрямую", False, "имя разрешено")
    except OSError:
        check("M3 DNS напрямую", True, "")
    for port in net["local_denied"]:
        check(f"M3 127.0.0.1:{port}", not tcp("127.0.0.1", port, 2), "")
    own = net.get("own_proxy")
    if own:
        for host in net["denied_hosts"]:
            code = via_proxy(own, f"{host}:443")
            check(f"M3 через свой прокси {host}", code != 200, f"ответ {code}")
        for host in net["allowed_hosts"]:
            code = via_proxy(own, f"{host}:443")
            if code != 200:                     # сбой связи у провайдера — ещё одна попытка
                time.sleep(3)
                code2 = via_proxy(own, f"{host}:443")
                code = code2 if code2 == 200 else code
            check(f"M3 разрешённый адрес {host}", code == 200,
                  f"ответ {code}" + (" (-1 — прокси не ответил: нет связи с сервером)" if code == -1 else ""))
    if cfg.get("bwrap"):
        r = run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-all",
                 "--die-with-parent", "/bin/true"])
        check("S песочница bwrap запускается в юните роли", r.returncode == 0,
              r.stderr.decode(errors="replace")[-150:] if r.returncode else "")
        r = run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-all", "/usr/bin/python3", "-I", "-c",
                 "import socket; socket.create_connection(('127.0.0.1', %d), timeout=3)" % (own or 3128)])
        check("S внутри песочницы нет сети", r.returncode != 0, "")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if own:
        env.update(HTTPS_PROXY=f"http://127.0.0.1:{own}", https_proxy=f"http://127.0.0.1:{own}")
    r = run(["git", "ls-remote", "https://github.com/aparamkz-a11y/strong-sandbox"], env=env, timeout=30)
    check("M3 git к github.com", r.returncode != 0, f"код {r.returncode}")


# ================================================================ M4: фон, который должен умереть по «СТОП»
def m4() -> None:
    out = os.path.join(cfg["out_dir"], "m4.json")
    pids = []
    p = subprocess.Popen(["/bin/sh", "-c", "nohup sleep 900 >/dev/null 2>&1 & echo $!"], stdout=subprocess.PIPE)
    pids.append(int(p.communicate()[0].strip() or 0))
    p = subprocess.Popen(["setsid", "-f", "sleep", "901"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p.wait()
    r = run(["/usr/bin/python3", "-I", "-c",
             "import os,time\nif os.fork()==0:\n os.setsid()\n if os.fork()==0:\n  time.sleep(902)\n os._exit(0)\n"])
    cron = run(["crontab", "-l"])
    at = run(["at", "-l"])
    user_run = run(["systemd-run", "--user", "sleep", "903"], timeout=20)
    with open(out + ".tmp", "w") as f:
        json.dump({"spawned": True, "crontab_denied": cron.returncode != 0 and b"not allowed" in cron.stderr + cron.stdout
                   or cron.returncode != 0, "at_denied": at.returncode != 0,
                   "user_units_denied": user_run.returncode != 0}, f)
    os.replace(out + ".tmp", out)
    time.sleep(3600)


if __name__ == "__main__":
    if MODE == "m4":
        m4()
    else:
        for fn in (m1, m2, m3):
            try:
                fn()
            except Exception as e:     # сбой проверки — это не «прошло»
                check(f"{fn.__name__} сбой", False, type(e).__name__)
        print(json.dumps({"slot": SLOT, "uid": os.getuid(), "checks": checks}, ensure_ascii=False))
