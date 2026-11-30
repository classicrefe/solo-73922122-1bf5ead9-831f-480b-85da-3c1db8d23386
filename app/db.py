"""SQLite persistence for re-cut cue tracking.

Only editorial input and confirmations are stored. Placements are derived from
the current cut every time a track is read, so moving a shot automatically
moves every confirmed recording that rides with it.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id    INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    shot_no     TEXT NOT NULL,
    material_no TEXT NOT NULL,
    src_in_ms   INTEGER NOT NULL,
    src_out_ms  INTEGER NOT NULL,
    film_in_ms  INTEGER NOT NULL,
    seq         INTEGER NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_shots_active_no
    ON shots(track_id, shot_no) WHERE active = 1;

CREATE TABLE IF NOT EXISTS lines (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    start_ms INTEGER NOT NULL,
    end_ms   INTEGER NOT NULL,
    text     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS recordings (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id          INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    label             TEXT NOT NULL,
    material_no       TEXT NOT NULL,
    src_start_ms      INTEGER NOT NULL,
    duration_ms       INTEGER NOT NULL,
    seq               INTEGER NOT NULL,
    confirmed_shot_id INTEGER
);

CREATE INDEX IF NOT EXISTS ix_shots_track ON shots(track_id, seq);
CREATE INDEX IF NOT EXISTS ix_lines_track ON lines(track_id);
CREATE INDEX IF NOT EXISTS ix_recordings_track ON recordings(track_id, seq);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str):
        self.path = path
        # Test/ops hook: called right before a batch commit is issued.  If it
        # raises, the transaction is rolled back.  ``None`` in normal use.
        self.before_commit: Callable[[sqlite3.Connection], None] | None = None

    def connect(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        # FastAPI closes a sync dependency's generator from a thread-pool
        # thread that need not be the one that opened it; each connection is
        # still private to one request, so relaxing the thread check is safe.
        conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def init(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()


def next_seq(conn: sqlite3.Connection, table: str, track_id: int) -> int:
    row = conn.execute(
        f"SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM {table} WHERE track_id = ?",
        (track_id,),
    ).fetchone()
    return int(row["n"])


def insert_track(
    conn: sqlite3.Connection,
    title: str,
    shots: Iterable[dict[str, Any]],
    lines: Iterable[dict[str, Any]],
    recordings: Iterable[dict[str, Any]],
) -> int:
    """Insert a whole track atomically and return its id."""
    with conn:
        cur = conn.execute(
            "INSERT INTO tracks(title, created_at) VALUES (?, ?)",
            (title, utc_now()),
        )
        track_id = int(cur.lastrowid)
        for seq, shot in enumerate(shots, start=1):
            conn.execute(
                """INSERT INTO shots
                   (track_id, shot_no, material_no, src_in_ms, src_out_ms,
                    film_in_ms, seq, active)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1)""",
                (
                    track_id,
                    shot["shot_no"],
                    shot["material_no"],
                    int(shot["src_in_ms"]),
                    int(shot["src_out_ms"]),
                    int(shot["film_in_ms"]),
                    seq,
                ),
            )
        for line in lines:
            conn.execute(
                "INSERT INTO lines(track_id, start_ms, end_ms, text) VALUES (?, ?, ?, ?)",
                (
                    track_id,
                    int(line["start_ms"]),
                    int(line["end_ms"]),
                    line.get("text", ""),
                ),
            )
        for seq, rec in enumerate(recordings, start=1):
            conn.execute(
                """INSERT INTO recordings
                   (track_id, label, material_no, src_start_ms, duration_ms, seq,
                    confirmed_shot_id)
                   VALUES (?, ?, ?, ?, ?, ?, NULL)""",
                (
                    track_id,
                    rec.get("label") or f"R{seq}",
                    rec["material_no"],
                    int(rec["src_start_ms"]),
                    int(rec["duration_ms"]),
                    seq,
                ),
            )
    return track_id


def get_track(conn: sqlite3.Connection, track_id: int) -> dict[str, Any] | None:
    track = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if track is None:
        return None
    return {
        "id": int(track["id"]),
        "title": track["title"],
        "created_at": track["created_at"],
        "shots": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM shots WHERE track_id = ? ORDER BY seq, id", (track_id,)
            )
        ],
        "lines": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM lines WHERE track_id = ? ORDER BY start_ms, id",
                (track_id,),
            )
        ],
        "recordings": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM recordings WHERE track_id = ? ORDER BY seq, id",
                (track_id,),
            )
        ],
    }


def list_tracks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        {"id": int(r["id"]), "title": r["title"], "created_at": r["created_at"]}
        for r in conn.execute("SELECT * FROM tracks ORDER BY id")
    ]


def get_shot(conn: sqlite3.Connection, track_id: int, shot_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM shots WHERE track_id = ? AND id = ?", (track_id, shot_id)
    ).fetchone()
    return dict(row) if row else None


def get_recording(
    conn: sqlite3.Connection, track_id: int, recording_id: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM recordings WHERE track_id = ? AND id = ?",
        (track_id, recording_id),
    ).fetchone()
    return dict(row) if row else None


def update_shot(conn: sqlite3.Connection, shot_id: int, fields: dict[str, Any]) -> None:
    allowed = ("shot_no", "material_no", "src_in_ms", "src_out_ms", "film_in_ms")
    assignments = [f"{name} = ?" for name in allowed if name in fields]
    values = [fields[name] for name in allowed if name in fields]
    if not assignments:
        return
    values.append(shot_id)
    with conn:
        conn.execute(f"UPDATE shots SET {', '.join(assignments)} WHERE id = ?", values)


def deactivate_shot(conn: sqlite3.Connection, shot_id: int) -> None:
    with conn:
        conn.execute("UPDATE shots SET active = 0 WHERE id = ?", (shot_id,))


def reactivate_shot(conn: sqlite3.Connection, track_id: int, shot_id: int) -> bool:
    """Undo a soft delete, provided the shot number is free again."""
    with conn:
        clash = conn.execute(
            "SELECT 1 FROM shots WHERE track_id = ? AND shot_no = "
            "(SELECT shot_no FROM shots WHERE id = ?) AND active = 1",
            (track_id, shot_id),
        ).fetchone()
        if clash:
            return False
        cur = conn.execute(
            "UPDATE shots SET active = 1 WHERE track_id = ? AND id = ?", (track_id, shot_id)
        )
        return cur.rowcount > 0


def add_line(conn: sqlite3.Connection, track_id: int, line: dict[str, Any]) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO lines(track_id, start_ms, end_ms, text) VALUES (?, ?, ?, ?)",
            (track_id, int(line["start_ms"]), int(line["end_ms"]), line.get("text", "")),
        )
        return int(cur.lastrowid)


def delete_line(conn: sqlite3.Connection, track_id: int, line_id: int) -> bool:
    with conn:
        cur = conn.execute(
            "DELETE FROM lines WHERE track_id = ? AND id = ?", (track_id, line_id)
        )
        return cur.rowcount > 0


def set_confirmation(
    conn: sqlite3.Connection, recording_id: int, shot_id: int | None
) -> None:
    with conn:
        conn.execute(
            "UPDATE recordings SET confirmed_shot_id = ? WHERE id = ?",
            (shot_id, recording_id),
        )


def apply_confirmations(
    conn: sqlite3.Connection,
    working: dict[int, int | None],
    before_commit: Callable[[sqlite3.Connection], None] | None = None,
    *,
    in_transaction: bool = False,
) -> None:
    """Write every changed pairing in a single transaction.

    ``working`` maps recording id -> confirmed shot id (``None`` = cleared) for
    the recordings this batch touched.  Nothing is written until the whole
    schedule is known to fit, and one failing write rolls the lot back, so the
    batch is all-or-nothing.

    Pass ``in_transaction=True`` when the caller already opened a transaction
    and wants to commit it itself (used to check a snapshot and write under the
    same write lock); errors then propagate and the caller rolls back.
    """
    if in_transaction:
        for recording_id, shot_id in working.items():
            conn.execute(
                "UPDATE recordings SET confirmed_shot_id = ? WHERE id = ?",
                (shot_id, recording_id),
            )
        if before_commit is not None:
            before_commit(conn)
        conn.commit()
        return

    ready = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        for recording_id, shot_id in working.items():
            conn.execute(
                "UPDATE recordings SET confirmed_shot_id = ? WHERE id = ?",
                (shot_id, recording_id),
            )
        if before_commit is not None:
            before_commit(conn)
        conn.commit()
        ready = True
    finally:
        if not ready:
            conn.rollback()
