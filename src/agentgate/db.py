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
    mark_pending()     -> "pending"     (waiting for a human in the dashboard,
                                         until its deadline, `expires_at`)
    decide_pending()   -> "approved"    (then forwarded, ending as "completed"
                                         or "failed" like any other call)
                       or "rejected"    (a human said no)
    resolve_pending()  -> "timed_out"   (nobody decided in time)
                       or "cancelled"   (the agent gave up waiting)

If the proxy is killed while a call waits, nothing is left to move it out of
"pending". The deadline is how the dashboard can tell (see is_expired).
"""

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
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
    duration_ms REAL,               -- how long upstream took
    expires_at  TEXT,               -- if it needed approval: the deadline for deciding
    note        TEXT,               -- if a human rejected it: what they told the agent
    workspace   TEXT                -- the policy's workspace folder (absolute), if it has one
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


# Which version of the tables above a database file has. SQLite keeps one
# number per file for exactly this, `PRAGMA user_version`, which starts at 0.
#   0: a new, empty file, or one made before we kept track (no expires_at)
#   1: calls.expires_at added
#   2: calls.note added
#   3: calls.workspace added
SCHEMA_VERSION = 3

# Columns added to `calls` since version 0, for upgrading older files. To add
# another one: put it in SCHEMA and here, and raise SCHEMA_VERSION.
ADDED_COLUMNS = {"expires_at": "TEXT", "note": "TEXT", "workspace": "TEXT"}


def init_db(path: str | Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open (or create) the database file and make sure its tables are up to date.

    By default Python refuses to use the connection from any thread but this
    one. Pass check_same_thread=False only if the caller makes sure that two
    threads never use it at the same time (the dashboard does, see get_conn).
    """
    # autocommit=True: every statement is saved the moment it runs. Each of
    # our writes is a single statement, and we want the dashboard to see it
    # straight away, so there's nothing to gain from grouping them.
    conn = sqlite3.connect(path, autocommit=True, check_same_thread=check_same_thread)

    # Rows come back as sqlite3.Row, which can be read by column name
    # (row["tool"]) as well as by position (row[2]).
    conn.row_factory = sqlite3.Row

    # WAL ("write-ahead log") mode lets readers (the dashboard) read while a
    # writer (the proxy) writes, instead of one blocking the other. The
    # setting is stored in the file, so it only really needs setting once.
    use_wal(conn)

    if schema_version(conn) < SCHEMA_VERSION:
        upgrade_schema(conn)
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


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def upgrade_schema(conn: sqlite3.Connection) -> None:
    """Create the tables, or bring an older file up to date, keeping its rows.

    `CREATE TABLE IF NOT EXISTS` does nothing if the table is already there,
    even if it lacks a new column. So an older file needs an ALTER TABLE.
    """
    # The proxy and the dashboard may open an old file at the same moment.
    # BEGIN IMMEDIATE lets one in and makes the other wait, so they can't both
    # add the column (the second one would fail). If anything goes wrong
    # halfway, ROLLBACK leaves the file as it was.
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Look again, now that nobody else can be changing it: the other
        # process may have done the upgrade while we waited our turn.
        if schema_version(conn) < SCHEMA_VERSION:
            conn.execute(SCHEMA)
            conn.execute(SNAPSHOTS_SCHEMA)
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(calls)")]
            # Column names and PRAGMA values can't be ? placeholders. F-strings
            # are fine here because these are our own constants, never outside
            # input.
            for name, sql_type in ADDED_COLUMNS.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE calls ADD COLUMN {name} {sql_type}")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def now_iso(plus_seconds: float = 0) -> str:
    """The current time as text, e.g. '2026-12-05T21:14:03.120+00:00', or a
    time that many seconds from now.

    UTC, so times from different machines or time zones compare correctly.
    ISO 8601 text also sorts in time order, which makes ORDER BY ts work, and
    lets us compare a deadline with the time now using plain < and >.
    """
    when = datetime.now(UTC) + timedelta(seconds=plus_seconds)
    return when.isoformat(timespec="milliseconds")


def insert_call(
    conn: sqlite3.Connection, tool: str, args: dict, workspace: str | None = None
) -> int:
    """Record that a call arrived, and return its new row id.

    `workspace` is only for display: it lets the dashboard show "notes.txt"
    rather than a long absolute path. It's saved with each call because the
    dashboard never reads the policy, and proxies sharing a file can differ.
    """
    # The `?` placeholders are a *parameterized query*: the values travel to
    # SQLite separately from the SQL text, so a tool name or argument like
    # "x'); DROP TABLE calls; --" is stored as plain data and can never run
    # as SQL. Never build SQL by pasting values into the string with f-strings.
    cursor = conn.execute(
        "INSERT INTO calls (ts, tool, args_json, status, workspace) VALUES (?, ?, ?, ?, ?)",
        (now_iso(), tool, json.dumps(args), "received", workspace),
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


def mark_pending(conn: sqlite3.Connection, call_id: int, timeout: float) -> None:
    """Mark a call as waiting for a human decision, for `timeout` seconds."""
    conn.execute(
        "UPDATE calls SET status = 'pending', expires_at = ? WHERE id = ?",
        (now_iso(plus_seconds=timeout), call_id),
    )


def is_expired(call: sqlite3.Row) -> bool:
    """True if a call still says "pending" although its deadline has passed.

    The proxy closes a call within a moment of its deadline. So if it's still
    open, the proxy has most likely been killed, and approving the call would
    do nothing: there's no one left to forward it.

    A pending call with no deadline comes from before we stored them. It
    counts as expired too: when we can't tell, don't offer to approve it.
    """
    if call["status"] != "pending":
        return False
    return call["expires_at"] is None or call["expires_at"] <= now_iso()


def decide_pending(
    conn: sqlite3.Connection, call_id: int, new_status: str, note: str | None = None
) -> bool:
    """Record a human's decision: "approved" or "rejected". True if it counted.

    `note` is what a reviewer wants the agent to know about a rejection. It's
    saved in the same UPDATE as the status, so the proxy can never see
    "rejected" before the note is there.

    Like resolve_pending below, but it also refuses once the deadline has
    passed. The deadline is part of the same UPDATE, so there's no gap between
    checking the time and writing the decision. (A missing deadline is NULL,
    and in SQL `NULL > x` is never true, so those calls are refused as well.)
    """
    cursor = conn.execute(
        """
        UPDATE calls SET status = ?, note = ?
        WHERE id = ? AND status = 'pending' AND expires_at > ?
        """,
        (new_status, note, call_id, now_iso()),
    )
    return cursor.rowcount == 1


def resolve_pending(conn: sqlite3.Connection, call_id: int, new_status: str) -> bool:
    """Move a call out of "pending", but only if it is still pending.

    Used by the proxy, which is allowed to do this after the deadline: that's
    when it records "timed_out". Human decisions go through decide_pending.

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
