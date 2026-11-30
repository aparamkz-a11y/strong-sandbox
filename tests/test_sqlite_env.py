"""Окружение: SQLite должна понимать unixepoch('subsec'), иначе DBOS пишет пустое время."""
import sqlite3

import pytest

from core.app import require_sqlite


def test_old_sqlite_is_rejected():
    with pytest.raises(SystemExit, match="3.40.1 < 3.42"):
        require_sqlite((3, 40, 1))


def test_new_sqlite_is_accepted():
    require_sqlite((3, 42, 0))


def test_current_sqlite_supports_subsec():
    require_sqlite()
    value = sqlite3.connect(":memory:").execute("select unixepoch('subsec')").fetchone()[0]
    assert value is not None
