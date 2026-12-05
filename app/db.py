"""Tiny JSON document store on SQLite (incidents, handoffs, scenario runs, chat log)."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

TABLES = ("incidents", "handoffs", "scenario_runs", "chat_log")


class DocStore:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            for t in TABLES:
                self.conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {t} (id TEXT PRIMARY KEY, seq INTEGER, data TEXT NOT NULL)"
                )
            self.conn.commit()
        self._seq = 0

    def put(self, table: str, id: str, doc: dict) -> None:
        assert table in TABLES
        with self.lock:
            self._seq += 1
            self.conn.execute(
                f"INSERT INTO {table}(id, seq, data) VALUES(?,?,?) "
                f"ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (id, self._seq, json.dumps(doc, default=str)),
            )
            self.conn.commit()

    def get(self, table: str, id: str) -> dict | None:
        assert table in TABLES
        with self.lock:
            row = self.conn.execute(f"SELECT data FROM {table} WHERE id=?", (id,)).fetchone()
        return json.loads(row[0]) if row else None

    def all(self, table: str) -> list[dict]:
        assert table in TABLES
        with self.lock:
            rows = self.conn.execute(f"SELECT data FROM {table} ORDER BY seq").fetchall()
        return [json.loads(r[0]) for r in rows]

    def clear(self) -> None:
        with self.lock:
            for t in TABLES:
                self.conn.execute(f"DELETE FROM {t}")
            self.conn.commit()
