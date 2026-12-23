"""The call log: one SQLite row per tool call that passes through agentgate.

SQLite is a whole database in a single file, built into Python (`sqlite3`),
so there is no server to install or run. The dashboard (a separate process)
reads and updates this same file while the proxy writes to it.

A call's life in the table:
    insert_call()  -> status "received"   (written *before* forwarding, so a
                                           crash mid-call still leaves a trace)
    finish_call()  -> status "completed"  (upstream answered; is_error says
                                           whether the tool itself failed)
                   or status "failed"     (upstream never answered properly)
                   or status "denied"     (the policy blocked it; never forwarded)

Calls that need approval take a detour first:
    mark_pending()     -> "pending"     (waiting for a human in the dashboard)
    resolve_pending()  -> "approved"    (then forwarded, ending as "completed"
                                         or "failed" like any other call)
                       or "rejected"    (a human said no)
                       or "timed_out"   (nobody decided in time)
                       or "cancelled"   (the agent gave up waiting)
"""

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

# The table, created on first use. `IF NOT EXISTS` makes this safe to run
# every time the proxy starts.
SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,   -- when the call arrived, ISO 8601 in UTC
    tool        TEXT    NOT NULL,
    args_json   TEXT    NOT NULL,   -- the arguments, as JSON text
    status      TEXT    NOT NULL,   -- received / pending / completed / ... (see top of file)
    decision    TEXT,               -- policy decision: allow / deny / require_approval
    rule        TEXT,               -- which part of the policy decided
    result_json TEXT,               -- what we sent back to the agent, as JSON
    is_error    INTEGER,            -- 1 if the tool reported an error, 0 if not
    duration_ms REAL                -- how long upstream took
)
"""

# One row per call that changed a file under an `undo:` policy: what the file
# looked like before the call, so it can be put back (see snapshots.py).
SNAPSHOTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    call_id       INTEGER PRIMARY KEY REFERENCES calls(id),
    kind          TEXT    NOT NULL,  -- what was saved; only "file" so far
    root          TEXT    NOT NULL,  -- the workspace folder (absolute)
    path          TEXT    NOT NULL,  -- the file (absolute, inside root)
    existed       INTEGER,           -- 1 if the file existed before the call
    content       BLOB,              -- its bytes before the call
    skipped       TEXT,              -- why no copy was saved (e.g. too big), else NULL
    after_existed INTEGER,           -- did the file exist right after the call?
    after_sha256  TEXT,              -- fingerprint of its bytes right after the call
    taken_at      TEXT    NOT NULL,
    restored_at   TEXT               -- set once the call has been undone
)
"""


def init_db(path: str | Path) -> sqlite3.Connection:
    """Open (or create) the database file and make sure the table exists."""
    # autocommit=True: every statement is saved the moment it runs. Each of
    # our writes is a single statement, and we want the dashboard to see it
    # straight away, so there's nothing to gain from grouping them.
    conn = sqlite3.connect(path, autocommit=True)

    # Rows come back as sqlite3.Row, which can be read by column name
    # (row["tool"]) as well as by position (row[2]).
    conn.row_factory = sqlite3.Row

    # WAL ("write-ahead log") mode lets readers (the dashboard) read while a
    # writer (the proxy) writes, instead of one blocking the other. The
    # setting is stored in the file, so it only really needs setting once.
    use_wal(conn)

    conn.execute(SCHEMA)
    conn.execute(SNAPSHOTS_SCHEMA)
    return conn


def use_wal(conn: sqlite3.Connection) -> None:
    """Switch the file to WAL mode, trying again if another process is in the way.

    sqlite3 normally waits up to 5 seconds for a locked file by itself, but
    SQLite skips that wait for this one switch. Without the retry, starting
    the proxy and the dashboard together on a new file could, rarely, crash
    one of them with "database is locked".
    """
    deadline = time.monotonic() + 5
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > deadline:
                raise
            time.sleep(0.02)


def now_iso() -> str:
    """The current time as text, e.g. '2026-12-05T21:14:03.120+00:00'.

    UTC, so times from different machines or time zones compare correctly.
    ISO 8601 text also sorts in time order, which makes ORDER BY ts work.
    """
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def insert_call(conn: sqlite3.Connection, tool: str, args: dict) -> int:
    """Record that a call arrived, and return its new row id."""
    # The `?` placeholders are a *parameterized query*: the values travel to
    # SQLite separately from the SQL text, so a tool name or argument like
    # "x'); DROP TABLE calls; --" is stored as plain data and can never run
    # as SQL. Never build SQL by pasting values into the string with f-strings.
    cursor = conn.execute(
        "INSERT INTO calls (ts, tool, args_json, status) VALUES (?, ?, ?, ?)",
        (now_iso(), tool, json.dumps(args), "received"),
    )
    # lastrowid is typed "int | None" because it's None for statements that
    # don't insert a row. After an INSERT it's always set; the assert says so
    # (to readers and to the type checker).
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def set_decision(
    conn: sqlite3.Connection, call_id: int, decision: str, rule: str
) -> None:
    """Record what the policy decided for a call, and why."""
    conn.execute(
        "UPDATE calls SET decision = ?, rule = ? WHERE id = ?",
        (decision, rule, call_id),
    )


def mark_pending(conn: sqlite3.Connection, call_id: int) -> None:
    """Mark a call as waiting for a human decision."""
    conn.execute("UPDATE calls SET status = 'pending' WHERE id = ?", (call_id,))


def resolve_pending(conn: sqlite3.Connection, call_id: int, new_status: str) -> bool:
    """Move a call out of "pending", but only if it is still pending.

    Returns True if this call made the change, False if the call had
    already been resolved (or doesn't exist).

    Why the `AND status = 'pending'`: the dashboard (Approve/Reject) and the
    proxy (timeout) can both try to resolve the same call at nearly the same
    moment. Checking and updating in ONE statement means SQLite lets exactly
    one of them win. Reading the status first and updating in a second step
    would leave a gap where both see "pending" and both write, so a click
    could flip a call that had already timed out.
    """
    cursor = conn.execute(
        "UPDATE calls SET status = ? WHERE id = ? AND status = 'pending'",
        (new_status, call_id),
    )
    # rowcount = how many rows the UPDATE changed: 1 if we won, 0 if not.
    return cursor.rowcount == 1


def get_call(conn: sqlite3.Connection, call_id: int) -> sqlite3.Row | None:
    """One call by id, or None if there's no such call."""
    return conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()


def finish_call(
    conn: sqlite3.Connection,
    call_id: int,
    *,  # everything after this must be passed by name, so calls read clearly
    status: str,
    result_json: str,
    is_error: bool,
    duration_ms: float | None,
) -> None:
    """Record how a call ended."""
    conn.execute(
        """
        UPDATE calls
        SET status = ?, result_json = ?, is_error = ?, duration_ms = ?
        WHERE id = ?
        """,
        # SQLite has no boolean type, so True/False is stored as 1/0.
        (status, result_json, int(is_error), duration_ms, call_id),
    )


def recent_calls(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    """The newest calls first."""
    return conn.execute(
        "SELECT * FROM calls ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


# --- snapshots (used by snapshots.py) -----------------------------------------


def insert_snapshot(
    conn: sqlite3.Connection,
    call_id: int,
    *,
    root: str,
    path: str,
    existed: bool | None,
    content: bytes | None,
    skipped: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO snapshots (call_id, kind, root, path, existed, content, skipped, taken_at)
        VALUES (?, 'file', ?, ?, ?, ?, ?, ?)
        """,
        # sqlite3 stores Python `bytes` as a BLOB (raw bytes) and `None` as NULL.
        (call_id, root, path, existed, content, skipped, now_iso()),
    )


def set_snapshot_after(
    conn: sqlite3.Connection, call_id: int, after_existed: bool, after_sha256: str | None
) -> None:
    conn.execute(
        "UPDATE snapshots SET after_existed = ?, after_sha256 = ? WHERE call_id = ?",
        (after_existed, after_sha256, call_id),
    )


def get_snapshot(conn: sqlite3.Connection, call_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM snapshots WHERE call_id = ?", (call_id,)).fetchone()


def claim_restore(conn: sqlite3.Connection, call_id: int) -> bool:
    """Mark a snapshot as restored, unless it already is. True if we got it.

    Same idea as resolve_pending: one conditional UPDATE, so two Undo clicks
    arriving together can't both restore.
    """
    cursor = conn.execute(
        "UPDATE snapshots SET restored_at = ? WHERE call_id = ? AND restored_at IS NULL",
        (now_iso(), call_id),
    )
    return cursor.rowcount == 1


def unclaim_restore(conn: sqlite3.Connection, call_id: int) -> None:
    """Undo claim_restore, when restoring the file failed after all."""
    conn.execute("UPDATE snapshots SET restored_at = NULL WHERE call_id = ?", (call_id,))


def snapshots_for(conn: sqlite3.Connection, call_ids: list[int]) -> dict[int, sqlite3.Row]:
    """Snapshots for many calls at once, keyed by call id (without the file bytes)."""
    if not call_ids:
        return {}
    # One "?" per id, e.g. "?, ?, ?". The ids still travel as parameters;
    # only the number of placeholders is built into the SQL text.
    placeholders = ", ".join("?" for _ in call_ids)
    rows = conn.execute(
        f"""
        SELECT call_id, path, existed, skipped, after_existed, restored_at
        FROM snapshots WHERE call_id IN ({placeholders})
        """,
        call_ids,
    ).fetchall()
    return {row["call_id"]: row for row in rows}
