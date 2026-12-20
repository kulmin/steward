"""The cache's `search` table (DESIGN §3), the full-text index of events' and reports' text: whether this
SQLite has it (`has_search`), the one form its text is held and asked in (`searchable`), and adding rows to it
(`index`)."""

from __future__ import annotations

import sqlite3
import unicodedata
from collections.abc import Iterable


def has_search(connection: sqlite3.Connection) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'search'").fetchone() is not None


def searchable(text: str) -> str:
    """`text` in the one form `search` holds and is asked in, NFC, so text that is the same to a reader is the
    same to search: unicode61 alone folds only some NFD letters (a Latin one with one diacritic)."""
    return unicodedata.normalize("NFC", text)


def index(connection: sqlite3.Connection, rows: Iterable[tuple[str, str, str]]) -> None:
    """Add each (kind, ref, text) row to `search`, its text `searchable`; a SQLite without FTS5 has none."""
    if has_search(connection):
        connection.executemany(
            "INSERT INTO search(kind, ref, text) VALUES (?, ?, ?)",
            ((kind, ref, searchable(text)) for kind, ref, text in rows),
        )
