"""On-disk queue of Bluesky documents waiting to be uploaded.

The file must be on a local disk: SQLite's WAL mode does not work
over network filesystems.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any, NamedTuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS document (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run TEXT NOT NULL,
    name TEXT NOT NULL,
    doc TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS document_run ON document (run, id);
CREATE INDEX IF NOT EXISTS document_pending ON document (id) WHERE done = 0;
CREATE TABLE IF NOT EXISTS failed_run (run TEXT PRIMARY KEY, error TEXT NOT NULL);
"""


class QueuedDocument(NamedTuple):
    id: int
    run: str
    name: str
    doc: dict[str, Any]


def _to_builtin(value: Any) -> Any:
    """Convert numpy scalars and arrays, which Bluesky documents may contain."""
    if hasattr(value, "tolist"):
        return value.tolist()
    raise TypeError(f"Cannot serialize {type(value).__name__} in a document")


class DocumentQueue:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        # The RunEngine may call back from a thread other than the creating one.
        self._db = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False, timeout=10
        )
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def put(self, run: str, name: str, doc: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO document (run, name, doc) VALUES (?, ?, ?)",
            (run, name, json.dumps(doc, default=_to_builtin)),
        )

    def next_pending(self) -> QueuedDocument | None:
        """The oldest unprocessed document, ignoring runs that have failed."""
        row = self._db.execute(
            "SELECT id, run, name, doc FROM document WHERE done = 0 "
            "AND run NOT IN (SELECT run FROM failed_run) ORDER BY id LIMIT 1"
        ).fetchone()
        return self._load(row) if row else None

    def processed(self, run: str) -> list[QueuedDocument]:
        """Documents of a run that were already processed, in order."""
        rows = self._db.execute(
            "SELECT id, run, name, doc FROM document "
            "WHERE run = ? AND done = 1 ORDER BY id",
            (run,),
        )
        return [self._load(row) for row in rows]

    def identities(self) -> list[tuple[str, str, str]]:
        """Run, name and uid of documents that others refer to, oldest first."""
        return self._db.execute(
            "SELECT run, name, json_extract(doc, '$.uid') FROM document WHERE name "
            "IN ('start', 'descriptor', 'resource', 'stream_resource', 'stop') "
            "ORDER BY id"
        ).fetchall()

    def counts(self, run: str) -> dict[str, int]:
        """Number of documents of each kind received for a run."""
        return dict(
            self._db.execute(
                "SELECT name, count(*) FROM document WHERE run = ? GROUP BY name",
                (run,),
            ).fetchall()
        )

    def mark_done(self, item: QueuedDocument) -> None:
        """Record progress. A finished run is removed from the queue."""
        if item.name == "stop":
            self._db.execute("DELETE FROM document WHERE run = ?", (item.run,))
        else:
            self._db.execute("UPDATE document SET done = 1 WHERE id = ?", (item.id,))

    def mark_failed(self, run: str, error: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO failed_run (run, error) VALUES (?, ?)",
            (run, error),
        )

    def failed(self) -> list[tuple[str, str]]:
        return self._db.execute("SELECT run, error FROM failed_run").fetchall()

    def retry_failed(self) -> int:
        """Make failed runs pending again, continuing from where they stopped."""
        return self._db.execute("DELETE FROM failed_run").rowcount

    @staticmethod
    def _load(row: tuple[int, str, str, str]) -> QueuedDocument:
        return QueuedDocument(row[0], row[1], row[2], json.loads(row[3]))
