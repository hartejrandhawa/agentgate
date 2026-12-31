"""Tests for the call log (agentgate/db.py).

Each test gets a brand-new database in a temporary folder, via pytest's
built-in `tmp_path` fixture, so tests never touch your real agentgate.db
and can't affect each other.
"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentgate import db


@pytest.fixture
def conn(tmp_path):
    """A fresh, empty database for one test. Closed again afterwards."""
    connection = db.init_db(tmp_path / "test.db")
    yield connection  # the test runs here
    connection.close()


def test_init_db_creates_table_and_uses_wal(conn):
    tables = [row["name"] for row in conn.execute("SELECT name FROM sqlite_master")]
    assert "calls" in tables
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_init_db_twice_keeps_existing_rows(tmp_path):
    # Restarting the proxy must not wipe the log.
    path = tmp_path / "test.db"
    first = db.init_db(path)
    db.insert_call(first, "list_files", {})
    first.close()

    second = db.init_db(path)
    assert len(db.recent_calls(second)) == 1
    second.close()


def test_insert_call_records_a_received_row(conn):
    call_id = db.insert_call(
        conn, "pay_invoice", {"invoice_id": "INV-1", "amount": 42.5}
    )

    row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    assert row["tool"] == "pay_invoice"
    assert json.loads(row["args_json"]) == {"invoice_id": "INV-1", "amount": 42.5}
    assert row["status"] == "received"
    assert row["ts"].endswith("+00:00")  # stored in UTC
    # Nothing about the outcome yet.
    assert row["result_json"] is None
    assert row["is_error"] is None
    assert row["duration_ms"] is None


def test_insert_call_returns_increasing_ids(conn):
    first = db.insert_call(conn, "a", {})
    second = db.insert_call(conn, "b", {})
    assert second > first


def test_finish_call_fills_in_the_outcome(conn):
    call_id = db.insert_call(conn, "read_file", {"path": "missing.txt"})
    db.finish_call(
        conn,
        call_id,
        status="completed",
        result_json='{"content": [], "isError": true}',
        is_error=True,
        duration_ms=12.5,
    )

    row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    assert row["status"] == "completed"
    assert row["is_error"] == 1  # SQLite stores booleans as 1/0
    assert row["duration_ms"] == 12.5
    assert json.loads(row["result_json"]) == {"content": [], "isError": True}


def test_finish_call_only_touches_its_own_row(conn):
    first = db.insert_call(conn, "a", {})
    second = db.insert_call(conn, "b", {})
    db.finish_call(
        conn,
        first,
        status="completed",
        result_json="{}",
        is_error=False,
        duration_ms=1.0,
    )

    row = conn.execute("SELECT status FROM calls WHERE id = ?", (second,)).fetchone()
    assert row["status"] == "received"


def test_sql_injection_is_stored_as_plain_text(conn):
    # Thanks to the ? placeholders, this is just a strange tool name.
    nasty = "x'); DROP TABLE calls; --"
    db.insert_call(conn, nasty, {"path": nasty})

    rows = db.recent_calls(conn)
    assert rows[0]["tool"] == nasty
    assert json.loads(rows[0]["args_json"]) == {"path": nasty}


def test_recent_calls_is_newest_first_and_limited(conn):
    for name in ["first", "second", "third"]:
        db.insert_call(conn, name, {})

    rows = db.recent_calls(conn, limit=2)
    assert [row["tool"] for row in rows] == ["third", "second"]


def test_mark_pending_and_resolve(conn):
    call_id = db.insert_call(conn, "pay_invoice", {"amount": 500})
    db.mark_pending(conn, call_id, timeout=60)
    assert db.get_call(conn, call_id)["status"] == "pending"

    assert db.resolve_pending(conn, call_id, "approved") is True
    assert db.get_call(conn, call_id)["status"] == "approved"


def test_resolve_pending_only_works_once(conn):
    # The second attempt (say, a timeout racing a click) must not win.
    call_id = db.insert_call(conn, "pay_invoice", {"amount": 500})
    db.mark_pending(conn, call_id, timeout=60)

    assert db.resolve_pending(conn, call_id, "approved") is True
    assert db.resolve_pending(conn, call_id, "timed_out") is False
    assert db.get_call(conn, call_id)["status"] == "approved"


def test_resolve_pending_ignores_calls_that_are_not_pending(conn):
    call_id = db.insert_call(conn, "list_files", {})  # status "received"
    assert db.resolve_pending(conn, call_id, "approved") is False
    assert db.resolve_pending(conn, 9999, "approved") is False  # no such call


def test_human_decision_only_counts_before_the_deadline(conn):
    call_id = db.insert_call(conn, "pay_invoice", {"amount": 500})
    db.mark_pending(conn, call_id, timeout=-1)  # the deadline was a second ago

    assert db.is_expired(db.get_call(conn, call_id))
    assert db.decide_pending(conn, call_id, "approved") is False
    # The proxy can still close it: that's how "timed_out" gets recorded.
    assert db.resolve_pending(conn, call_id, "timed_out") is True
    assert not db.is_expired(db.get_call(conn, call_id))

    db.mark_pending(conn, call_id, timeout=60)
    assert not db.is_expired(db.get_call(conn, call_id))
    assert db.decide_pending(conn, call_id, "approved") is True


def test_note_is_saved_with_the_decision_or_not_at_all(conn):
    call_id = db.insert_call(conn, "pay_invoice", {"amount": 500})
    db.mark_pending(conn, call_id, timeout=-1)
    assert db.decide_pending(conn, call_id, "rejected", "too late") is False
    assert db.get_call(conn, call_id)["note"] is None

    db.mark_pending(conn, call_id, timeout=60)
    assert db.decide_pending(conn, call_id, "rejected", "use INV-5") is True
    assert db.get_call(conn, call_id)["note"] == "use INV-5"


# --- upgrading older files --------------------------------------------------


# The calls table as it was before `expires_at`. Written out in full rather than
# derived from db.SCHEMA, so later changes there can't quietly change this test.
OLD_CALLS_TABLE = """
CREATE TABLE calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,
    tool        TEXT    NOT NULL,
    args_json   TEXT    NOT NULL,
    status      TEXT    NOT NULL,
    decision    TEXT,
    rule        TEXT,
    result_json TEXT,
    is_error    INTEGER,
    duration_ms REAL
)
"""


@pytest.fixture
def old_file(tmp_path):
    """A database as made before `expires_at` existed, with one waiting call."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, autocommit=True)
    old.execute(OLD_CALLS_TABLE)
    old.execute(
        "INSERT INTO calls (ts, tool, args_json, status) VALUES (?, 'pay_invoice', '{}', 'pending')",
        (db.now_iso(),),
    )
    old.close()
    return path


def test_older_file_is_upgraded_and_keeps_its_rows(old_file):
    conn = db.init_db(old_file)
    [row] = db.recent_calls(conn)
    assert row["tool"] == "pay_invoice"
    assert row["expires_at"] is None
    assert db.schema_version(conn) == db.SCHEMA_VERSION

    # Its deadline is unknown, so it can't be approved.
    assert db.is_expired(row)
    assert db.decide_pending(conn, row["id"], "approved") is False
    conn.close()


def test_version_1_file_gets_only_what_it_lacks(old_file):
    # A file last opened by the version that added expires_at, but not note.
    old = sqlite3.connect(old_file, autocommit=True)
    old.execute("ALTER TABLE calls ADD COLUMN expires_at TEXT")
    old.execute("UPDATE calls SET expires_at = 'kept'")
    old.execute("PRAGMA user_version = 1")
    old.close()

    conn = db.init_db(old_file)
    [row] = db.recent_calls(conn)
    assert (row["expires_at"], row["note"], row["workspace"]) == ("kept", None, None)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    conn.close()


def test_two_processes_can_upgrade_the_same_file_at_once(old_file):
    # Threads stand in for the proxy and dashboard starting together. This also
    # covers the switch to WAL mode, which SQLite doesn't wait for (see use_wal).
    def open_it(_):
        conn = db.init_db(old_file)
        count = len(db.recent_calls(conn))
        conn.close()
        return count

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(open_it, range(8))) == [1] * 8


def test_get_call_returns_none_for_unknown_id(conn):
    assert db.get_call(conn, 9999) is None
