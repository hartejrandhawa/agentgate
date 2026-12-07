"""Tests for undo snapshots (agentgate/snapshots.py).

These play both parts by hand: the test changes files the way a tool would,
and calls take_snapshot / record_after around it the way the proxy does.
"""

import pytest

from agentgate import db, snapshots
from agentgate.snapshots import CannotUndo, NothingToUndo


@pytest.fixture
def conn(tmp_path):
    connection = db.init_db(tmp_path / "test.db")
    yield connection
    connection.close()


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def run_tool(conn, root, path, change, tool="write_file"):
    """Simulate one proxied call that changes `path` (relative to root).

    `change` is a function that makes the change, like the real tool would.
    Returns the call id.
    """
    call_id = db.insert_call(conn, tool, {"path": path})
    snapshots.take_snapshot(conn, call_id, root, "path", {"path": path})
    change()
    snapshots.record_after(conn, call_id)
    db.finish_call(
        conn,
        call_id,
        status="completed",
        result_json="{}",
        is_error=False,
        duration_ms=1.0,
    )
    return call_id


# --- the three basic undo cases ---------------------------------------------


def test_undo_an_overwrite_brings_back_the_old_bytes(conn, root):
    notes = root / "notes.txt"
    notes.write_bytes(b"original\r\nline two\n")  # mixed line endings on purpose

    call_id = run_tool(conn, root, "notes.txt", lambda: notes.write_text("overwritten"))
    message = snapshots.restore_snapshot(conn, call_id)

    assert notes.read_bytes() == b"original\r\nline two\n"  # byte for byte
    assert "restored notes.txt" in message


def test_undo_a_new_file_deletes_it(conn, root):
    new = root / "new.txt"

    call_id = run_tool(conn, root, "new.txt", lambda: new.write_text("hi"))
    message = snapshots.restore_snapshot(conn, call_id)

    assert not new.exists()
    assert "didn't exist before" in message


def test_undo_a_delete_brings_the_file_and_its_folder_back(conn, root):
    sub = root / "sub"
    sub.mkdir()
    report = sub / "report.bin"
    report.write_bytes(bytes(range(256)))  # binary, not text

    def delete_file_and_folder():
        report.unlink()
        sub.rmdir()

    call_id = run_tool(
        conn, root, "sub/report.bin", delete_file_and_folder, tool="delete_file"
    )
    snapshots.restore_snapshot(conn, call_id)

    assert report.read_bytes() == bytes(range(256))


# --- refusing to undo when it isn't safe --------------------------------------


def test_cannot_undo_twice(conn, root):
    notes = root / "notes.txt"
    notes.write_text("v1")
    call_id = run_tool(conn, root, "notes.txt", lambda: notes.write_text("v2"))

    snapshots.restore_snapshot(conn, call_id)
    with pytest.raises(CannotUndo, match="already been undone"):
        snapshots.restore_snapshot(conn, call_id)


def test_refuses_when_the_file_changed_after_the_call(conn, root):
    notes = root / "notes.txt"
    notes.write_text("v1")
    first = run_tool(conn, root, "notes.txt", lambda: notes.write_text("v2"))
    run_tool(conn, root, "notes.txt", lambda: notes.write_text("v3"))

    # Undoing the first call would silently throw away v3.
    with pytest.raises(CannotUndo, match="has changed since call"):
        snapshots.restore_snapshot(conn, first)
    assert notes.read_text() == "v3"


def test_undoing_newest_first_walks_back_through_history(conn, root):
    notes = root / "notes.txt"
    notes.write_text("v1")
    first = run_tool(conn, root, "notes.txt", lambda: notes.write_text("v2"))
    second = run_tool(conn, root, "notes.txt", lambda: notes.write_text("v3"))

    snapshots.restore_snapshot(conn, second)
    assert notes.read_text() == "v2"
    snapshots.restore_snapshot(conn, first)
    assert notes.read_text() == "v1"


def test_refuses_if_the_path_now_leads_outside_the_workspace(conn, root, tmp_path):
    # After the call, a folder in the path is swapped for a symlink to
    # somewhere else. Restoring must not follow it out of the workspace.
    outside = tmp_path / "outside"
    outside.mkdir()
    sub = root / "sub"
    sub.mkdir()
    target = sub / "a.txt"

    call_id = run_tool(conn, root, "sub/a.txt", lambda: target.write_text("new"))
    # Make the file look unchanged from the far side of the symlink too.
    (outside / "a.txt").write_text("new")
    target.unlink()
    sub.rmdir()
    sub.symlink_to(outside)

    with pytest.raises(CannotUndo, match="outside the workspace"):
        snapshots.restore_snapshot(conn, call_id)
    assert (outside / "a.txt").read_text() == "new"  # untouched


def test_no_snapshot_for_a_call_is_nothing_to_undo(conn):
    call_id = db.insert_call(conn, "send_email", {"to": "a@b.c"})
    with pytest.raises(NothingToUndo, match="no undo snapshot"):
        snapshots.restore_snapshot(conn, call_id)
    with pytest.raises(NothingToUndo, match="no call #999"):
        snapshots.restore_snapshot(conn, 999)


def test_a_failed_call_has_nothing_to_undo(conn, root):
    call_id = db.insert_call(conn, "write_file", {"path": "a.txt"})
    snapshots.take_snapshot(conn, call_id, root, "path", {"path": "a.txt"})
    db.finish_call(
        conn,
        call_id,
        status="completed",
        result_json="{}",
        is_error=True,
        duration_ms=1.0,
    )
    with pytest.raises(CannotUndo, match="didn't complete successfully"):
        snapshots.restore_snapshot(conn, call_id)


# --- when no copy is taken ------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ({"path": "../escape.txt"}, "outside the workspace"),
        ({"path": "/etc/hosts"}, "outside the workspace"),
        ({}, "missing or isn't text"),
        ({"path": 42}, "missing or isn't text"),
    ],
)
def test_bad_paths_are_skipped_not_copied(conn, root, args, reason):
    call_id = db.insert_call(conn, "write_file", args)
    snapshots.take_snapshot(conn, call_id, root, "path", args)

    snapshot = db.get_snapshot(conn, call_id)
    assert reason in snapshot["skipped"]
    assert snapshot["content"] is None


def test_folders_are_skipped(conn, root):
    (root / "folder").mkdir()
    call_id = db.insert_call(conn, "delete_file", {"path": "folder"})
    snapshots.take_snapshot(conn, call_id, root, "path", {"path": "folder"})
    assert "folder" in db.get_snapshot(conn, call_id)["skipped"]


def test_big_files_are_skipped_and_say_why(conn, root, monkeypatch):
    monkeypatch.setattr(snapshots, "MAX_SNAPSHOT_BYTES", 10)
    (root / "big.txt").write_text("more than ten bytes")

    call_id = run_tool(
        conn, root, "big.txt", lambda: (root / "big.txt").write_text("x")
    )

    assert "snapshot limit" in db.get_snapshot(conn, call_id)["skipped"]
    with pytest.raises(CannotUndo, match="snapshot limit"):
        snapshots.restore_snapshot(conn, call_id)


def test_snapshot_stores_absolute_path_inside_root(conn, root):
    call_id = db.insert_call(conn, "write_file", {"path": "./a/../b.txt"})
    snapshots.take_snapshot(conn, call_id, root, "path", {"path": "./a/../b.txt"})

    snapshot = db.get_snapshot(conn, call_id)
    assert snapshot["path"] == str((root / "b.txt").resolve())
    assert snapshot["existed"] == 0
