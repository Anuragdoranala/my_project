"""Candles saved on this computer in SQLite, so long histories download only once."""

import sqlite3
import threading
from contextlib import closing
from datetime import date
from pathlib import Path


class CandleCache:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        with self.lock, closing(self._open()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS candles (series TEXT, time INTEGER, "
                "open REAL, high REAL, low REAL, close REAL, volume INTEGER, "
                "PRIMARY KEY (series, time))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS coverage "
                "(series TEXT PRIMARY KEY, first TEXT, last TEXT)"
            )

    def _open(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def coverage(self, series: str) -> tuple[date, date] | None:
        """The date range already downloaded for this series."""
        with self.lock, closing(self._open()) as db:
            row = db.execute(
                "SELECT first, last FROM coverage WHERE series = ?", (series,)
            ).fetchone()
        return (date.fromisoformat(row[0]), date.fromisoformat(row[1])) if row else None

    def read(self, series: str, since: int) -> dict[int, list]:
        with self.lock, closing(self._open()) as db:
            rows = db.execute(
                "SELECT time, open, high, low, close, volume FROM candles "
                "WHERE series = ? AND time >= ? ORDER BY time",
                (series, since),
            ).fetchall()
        return {row[0]: list(row) for row in rows}

    def write(
        self, series: str, candles: dict[int, list], first: date, last: date,
        replace: bool = False,
    ) -> None:
        with self.lock, closing(self._open()) as db, db:
            if replace:
                db.execute("DELETE FROM candles WHERE series = ?", (series,))
            db.executemany(
                "INSERT OR REPLACE INTO candles VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(series, *candle[:6]) for candle in candles.values()],
            )
            db.execute(
                "INSERT OR REPLACE INTO coverage VALUES (?, ?, ?)",
                (series, str(first), str(last)),
            )
