"""Служебные команды ядра для программ сервера (запускаются от пользователя strong-core).

  python -m core.cli stop     — «СТОП» в закрытой базе: режим и остановка всех задач одной
                                транзакцией (как /stop владельца). Используется strong-kill,
                                когда ядро уже погашено. После перезапуска ядро продолжит «СТОП».
  python -m core.cli status   — режим одной строкой (без личных данных).
"""
from __future__ import annotations

import sys

from . import settings as S
from .store import Store


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd not in ("stop", "status"):
        print(__doc__)
        return 2
    store = Store(S.DB_PATH)
    if cmd == "stop":
        stopped = store.stop_all()
        store.release_dead_leases()
        print(f"СТОП записан в базу ядра, остановлено задач: {len(stopped)}")
    else:
        stopped = store.conn.execute("SELECT value FROM kv WHERE key='stopped'").fetchone()
        print("СТОП" if stopped and stopped[0] == "1" else "работа")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
