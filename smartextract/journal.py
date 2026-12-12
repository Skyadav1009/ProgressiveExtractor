"""Durable job and per-entry state transitions for crash recovery."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .archive import ExtractError


SCHEMA_VERSION = 1
ENTRY_FIELDS = ("phase", "staging", "identity", "digest", "allocated_before", "allocated_after")


class Journal:
    def __init__(self, path, *, create=False):
        self.path = Path(path)
        self.database = sqlite3.connect(self.path if create else self.path.as_uri() + "?mode=rw", uri=not create)
        self.database.row_factory = sqlite3.Row
        try:
            self.database.execute("PRAGMA journal_mode=DELETE")
            self.database.execute("PRAGMA synchronous=FULL")
            if create:
                self.database.executescript("""
                    PRAGMA user_version=1;
                    CREATE TABLE job (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE entry (
                        id INTEGER PRIMARY KEY,
                        phase TEXT NOT NULL DEFAULT 'pending' CHECK (phase IN
                            ('pending', 'prepared', 'reclaiming', 'done')),
                        staging TEXT,
                        identity TEXT,
                        digest TEXT,
                        allocated_before INTEGER NOT NULL DEFAULT 0,
                        allocated_after INTEGER NOT NULL DEFAULT 0
                    );
                """)
            if self.database.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ExtractError("Unsupported SmartExtract recovery journal version.")
        except BaseException:
            self.database.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.database.close()

    def initialize(self, job, entry_count):
        with self.database:
            self.database.executemany("INSERT INTO job VALUES (?, ?)",
                                      ((key, json.dumps(value)) for key, value in job.items()))
            self.database.executemany("INSERT INTO entry(id) VALUES (?)", ((index,) for index in range(entry_count)))

    def job(self):
        return {key: json.loads(value) for key, value in self.database.execute("SELECT key, value FROM job")}

    def set_job(self, key, value):
        with self.database:
            self.database.execute("INSERT OR REPLACE INTO job VALUES (?, ?)", (key, json.dumps(value)))

    def entries(self):
        return {row["id"]: row for row in self.database.execute("SELECT * FROM entry ORDER BY id")}

    def entry(self, index):
        return self.database.execute("SELECT * FROM entry WHERE id = ?", (index,)).fetchone()

    def update(self, index, **changes):
        if not changes or not set(changes).issubset(ENTRY_FIELDS):
            raise ValueError("Invalid recovery journal update.")
        assignments = ", ".join(f"{field} = ?" for field in changes)
        with self.database:
            response = self.database.execute(f"UPDATE entry SET {assignments} WHERE id = ?", (*changes.values(), index))
            if response.rowcount != 1:
                raise ExtractError("Missing entry in recovery journal.")


def job_summary(path):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as database:
        return {key: json.loads(value) for key, value in database.execute("SELECT key, value FROM job")}
