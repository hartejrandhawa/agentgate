"""Undo for file changes: save a copy of a file before a call, put it back later.

For tools with `undo: { type: file, path_arg: path }` in the policy:

    before the call:  take_snapshot()    saves whether the file existed, and its bytes
    after the call:   record_after()     saves a fingerprint of the file as the call left it
    Undo clicked:     restore_snapshot() puts the old bytes back (or deletes the
                                         file if it didn't exist before)

We keep raw *bytes*, not text. Bytes are exactly what's on disk, so any
file (text in any encoding, images, ...) comes back identical. Reading it
as text could change it, e.g. by converting line endings.

What undo honestly can't do is just as important:
  * tools without `undo:` (send_email, pay_invoice) can't be undone. An
    email can't be unsent, so the dashboard says so instead of pretending.
  * files over MAX_SNAPSHOT_BYTES aren't copied, so the database stays small.
    The call still runs; it just can't be undone, and the dashboard says why.
  * if the file changed again after the call (say, a later call wrote to
    it), undo refuses, so it never silently throws away the later change.
"""

import hashlib
import logging
import sqlite3
from pathlib import Path
from typing import Any

from agentgate import db

logger = logging.getLogger("agentgate.snapshots")

# 5 MB. A module-level constant so tests can lower it with monkeypatch.
MAX_SNAPSHOT_BYTES = 5 * 1024 * 1024


class UndoError(Exception):
    """A call can't be undone. The message says why, in plain words."""


class NothingToUndo(UndoError):
    """There's no such call, or it has no snapshot. (The dashboard returns 404.)"""


class CannotUndo(UndoError):
    """There is a snapshot, but undoing now isn't safe or possible. (409)"""


def inside(root: Path, path: Path) -> bool:
    """True if `path`, with every symlink and ".." followed, is inside `root`.

    .resolve() works out where a path *really* points, so "../../etc/passwd"
    or a symlink to your home folder can't sneak out of the workspace.
    """
    return path.resolve().is_relative_to(root.resolve())


def file_state(path: Path) -> tuple[bool, str | None]:
    """(does it exist?, SHA-256 fingerprint of its bytes or None).

    A SHA-256 fingerprint is 64 hex characters that change completely if even
    one byte of the file changes, so comparing fingerprints tells us whether
    the file is still exactly as we left it, without storing a second copy.
    """
    if path.is_file():
        return True, hashlib.sha256(path.read_bytes()).hexdigest()
    return path.exists(), None


def take_snapshot(
    conn: sqlite3.Connection,
    call_id: int,
    root: Path,
    path_arg: str,
    args: dict[str, Any],
) -> None:
    """Save the file a call is about to change. Never raises: the worst case is
    a snapshot marked "skipped", and the call itself still goes ahead."""
    root = root.resolve()
    raw_path = args.get(path_arg)

    def skip(path_text: str, reason: str) -> None:
        logger.warning("#%d: no undo snapshot: %s", call_id, reason)
        db.insert_snapshot(
            conn,
            call_id,
            root=str(root),
            path=path_text,
            existed=None,
            content=None,
            skipped=reason,
        )

    if not isinstance(raw_path, str):
        return skip(repr(raw_path), f"argument {path_arg!r} is missing or isn't text")

    # Same sandbox rule as the demo server: the path must stay in the workspace.
    # (If it doesn't, the upstream server should refuse the call anyway.)
    full_path = (root / raw_path).resolve()
    if not full_path.is_relative_to(root):
        return skip(raw_path, "the path is outside the workspace")

    try:
        if full_path.is_dir():
            return skip(str(full_path), "it's a folder, and only files can be undone")
        if full_path.is_file():
            size = full_path.stat().st_size
            if size > MAX_SNAPSHOT_BYTES:
                return skip(
                    str(full_path),
                    f"the file is {size / 1_000_000:.1f} MB, over the "
                    f"{MAX_SNAPSHOT_BYTES / 1_000_000:.0f} MB snapshot limit",
                )
            existed, content = True, full_path.read_bytes()
        elif full_path.exists():
            return skip(str(full_path), "it isn't a regular file")
        else:
            existed, content = False, None  # undo will delete it again
    except OSError as exc:  # e.g. no permission to read it
        return skip(str(full_path), f"couldn't read the file: {exc.strerror}")

    db.insert_snapshot(
        conn,
        call_id,
        root=str(root),
        path=str(full_path),
        existed=existed,
        content=content,
        skipped=None,
    )


def record_after(conn: sqlite3.Connection, call_id: int) -> None:
    """Fingerprint the file as the call left it, so a later undo can tell if
    anything has changed it since."""
    snapshot = db.get_snapshot(conn, call_id)
    if snapshot is None or snapshot["skipped"]:
        return
    existed, sha256 = file_state(Path(snapshot["path"]))
    db.set_snapshot_after(conn, call_id, existed, sha256)


def restore_snapshot(conn: sqlite3.Connection, call_id: int) -> str:
    """Undo a call's file change. Returns a short description of what was done.

    Raises NothingToUndo or CannotUndo, with a message for the dashboard.
    """
    call = db.get_call(conn, call_id)
    if call is None:
        raise NothingToUndo(f"no call #{call_id}")
    snapshot = db.get_snapshot(conn, call_id)
    if snapshot is None:
        raise NothingToUndo(
            f"call #{call_id} ({call['tool']}) has no undo snapshot: "
            "its tool has no `undo:` in the policy"
        )

    if snapshot["restored_at"]:
        raise CannotUndo(f"call #{call_id} has already been undone")
    if snapshot["skipped"]:
        raise CannotUndo(
            f"no copy was saved before call #{call_id}: {snapshot['skipped']}"
        )
    if (
        call["status"] != "completed"
        or call["is_error"]
        or snapshot["after_existed"] is None
    ):
        raise CannotUndo(
            f"call #{call_id} didn't complete successfully, so it changed nothing"
        )

    root = Path(snapshot["root"])
    path = Path(snapshot["path"])
    name = path.relative_to(root)

    # Check the sandbox again, now. Something may have replaced a folder on
    # the way with a symlink since the snapshot, which would make us write
    # somewhere outside the workspace.
    if not inside(root, path):
        raise CannotUndo(
            f"{name} now points outside the workspace, so it won't be touched"
        )

    after = (bool(snapshot["after_existed"]), snapshot["after_sha256"])
    if file_state(path) != after:
        raise CannotUndo(
            f"{name} has changed since call #{call_id} (maybe by a later call). "
            "Undo the later calls first, newest first."
        )

    if not db.claim_restore(conn, call_id):
        raise CannotUndo(f"call #{call_id} has already been undone")

    try:
        if snapshot["existed"]:
            # The folder may have been deleted along with the file.
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(snapshot["content"])
            message = f"restored {name} to how it was before call #{call_id}"
        else:
            path.unlink(missing_ok=True)
            message = f"removed {name}, which didn't exist before call #{call_id}"
    except OSError as exc:
        # Didn't work after all: release the claim so it can be tried again.
        db.unclaim_restore(conn, call_id)
        raise CannotUndo(f"couldn't restore {name}: {exc.strerror}") from None

    logger.info("#%d undone: %s", call_id, message)
    return message
