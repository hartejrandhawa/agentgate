"""The dashboard: a small web app over the same SQLite file the proxy writes.

    GET  /                          the page (index.html)
    GET  /api/calls                 recent calls, newest first, as JSON
    POST /api/calls/{id}/approve    let a pending call go ahead
    POST /api/calls/{id}/reject     block a pending call, with an optional note to the agent
    POST /api/calls/{id}/undo       put back the file a call changed

It's a separate process from the proxy. The agent starts and stops the
proxy whenever it likes, but the dashboard stays up, and one dashboard can
watch several proxies that share a database file.

Run it with:  agentgate dashboard --db agentgate.db
"""

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agentgate import db, snapshots

INDEX_HTML = Path(__file__).parent / "index.html"

LOCAL_HOSTS = ["127.0.0.1", "localhost"]


# --- dependencies -------------------------------------------------------------
# A FastAPI *dependency* is a function FastAPI calls for you before an
# endpoint runs; its result is passed in as an argument.


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """Each request gets its own database connection, closed afterwards.

    One connection per request means two requests never share one, and
    opening a SQLite file is cheap. The code after `yield` runs once the
    endpoint is done.

    FastAPI runs plain `def` functions on a pool of threads, and when requests
    overlap, this function and the endpoint can land on different threads. So
    we turn off sqlite3's "same thread only" check. That's safe here because
    one request's steps run one after another, never at the same time.
    """
    conn = db.init_db(request.app.state.db_path, check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


# `Annotated[type, Depends(...)]` tells FastAPI how to fill in a parameter.
# Naming it once keeps the endpoint signatures short.
Conn = Annotated[sqlite3.Connection, Depends(get_conn)]


def require_dashboard_header(
    x_agentgate: Annotated[str | None, Header()] = None,
) -> None:
    """Refuse button clicks that didn't come from our own page.

    Any website you visit could make your browser send a plain POST to
    http://127.0.0.1:8765/api/calls/5/approve (this is called CSRF,
    cross-site request forgery). But a browser only lets another site add a
    custom header like X-Agentgate if our server agrees first (a "CORS
    preflight"), and ours never does. So only our own page can send it.
    (FastAPI turns the parameter name x_agentgate into the header X-Agentgate.)
    """
    if x_agentgate != "1":
        raise HTTPException(403, "missing X-Agentgate header")


# --- routes -------------------------------------------------------------------
# A router collects routes; create_app attaches it to an app.

router = APIRouter()


@router.get("/")
def index() -> FileResponse:
    return FileResponse(INDEX_HTML)


@router.get("/api/calls")
def list_calls(
    conn: Conn,
    # Query(ge=1, le=500): ?limit= must be from 1 to 500; FastAPI checks it.
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    rows = db.recent_calls(conn, limit)
    # One query for all the snapshots, rather than one query per call.
    snaps = db.snapshots_for(conn, [row["id"] for row in rows])
    calls = []
    for row in rows:
        call = row_to_dict(row)
        if db.is_expired(row):
            # Only in what we send to the page. The row itself stays "pending":
            # that's the last thing the proxy wrote, and reading the list
            # shouldn't change the log.
            call["status"] = "expired"
        call["undo"] = undo_info(row, snaps.get(row["id"]))
        calls.append(call)
    return calls


class Rejection(BaseModel):
    """What the page sends along with Reject. FastAPI reads a parameter with a
    pydantic model type from the request's JSON body, and checks it."""

    note: str = Field(default="", max_length=500)


# `{call_id}` in the path becomes the function's `call_id` argument, and the
# `int` type hint makes FastAPI reject /api/calls/abc with an error (422).
@router.post(
    "/api/calls/{call_id}/approve", dependencies=[Depends(require_dashboard_header)]
)
def approve(call_id: int, conn: Conn) -> dict[str, Any]:
    return resolve(conn, call_id, "approved")


@router.post(
    "/api/calls/{call_id}/reject", dependencies=[Depends(require_dashboard_header)]
)
def reject(call_id: int, conn: Conn, body: Rejection | None = None) -> dict[str, Any]:
    # A note of only spaces is no note. `or None` turns "" into None.
    note = (body.note.strip() or None) if body else None
    return resolve(conn, call_id, "rejected", note)


@router.post("/api/calls/{call_id}/undo", dependencies=[Depends(require_dashboard_header)])
def undo(call_id: int, conn: Conn) -> dict[str, str]:
    try:
        return {"message": snapshots.restore_snapshot(conn, call_id)}
    except snapshots.NothingToUndo as exc:
        raise HTTPException(404, str(exc)) from None
    except snapshots.CannotUndo as exc:
        raise HTTPException(409, str(exc)) from None


def undo_info(call: sqlite3.Row, snap: sqlite3.Row | None) -> dict[str, str | None]:
    """Whether the page should offer Undo for a call, and if not, why not.

    state is one of:
      available    show an Undo button
      undone       already undone
      unavailable  there is a snapshot, but it can't be used (reason says why)
      none         no snapshot: this tool isn't reversible
    """
    if snap is None:
        return {"state": "none", "reason": None}
    if snap["restored_at"]:
        return {"state": "undone", "reason": None}
    if snap["skipped"]:
        return {"state": "unavailable", "reason": snap["skipped"]}
    if call["status"] == "completed" and not call["is_error"] and snap["after_existed"] is not None:
        return {"state": "available", "reason": None}
    return {"state": "unavailable", "reason": "the call didn't complete, so nothing changed"}


def resolve(
    conn: sqlite3.Connection, call_id: int, new_status: str, note: str | None = None
) -> dict[str, Any]:
    """Approve or reject a call, if it's still waiting."""
    if db.decide_pending(conn, call_id, new_status, note):
        row = db.get_call(conn, call_id)
        assert row is not None  # we just updated it
        return row_to_dict(row)

    # decide_pending refused. Work out why, for a useful error.
    row = db.get_call(conn, call_id)
    if row is None:
        raise HTTPException(404, f"no call #{call_id}")
    if db.is_expired(row):
        raise HTTPException(
            409, f"call #{call_id} has expired: nothing is waiting for an answer any more"
        )
    # 409 Conflict: the request was fine, but the call has moved on
    # (e.g. it timed out a moment before the click).
    raise HTTPException(
        409, f"call #{call_id} is no longer pending (it is {row['status']})"
    )


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """A database row as JSON-friendly data, with the JSON columns decoded."""
    data = dict(row)
    data["args"] = json.loads(data.pop("args_json"))
    result_json = data.pop("result_json")
    data["result"] = json.loads(result_json) if result_json else None
    data["is_error"] = None if data["is_error"] is None else bool(data["is_error"])
    return data


# --- the app ------------------------------------------------------------------


def create_app(db_path: str | Path, allowed_hosts: list[str] = LOCAL_HOSTS) -> FastAPI:
    """Build the web app for one database file.

    A function that builds the app (instead of one global `app`) lets tests
    make a fresh app pointed at a temporary database.
    """
    app = FastAPI(title="agentgate dashboard")
    # app.state is a place to keep our own settings where dependencies
    # (like get_conn above) can reach them through request.app.
    app.state.db_path = db_path
    app.include_router(router)

    # Only answer requests addressed to this machine by name. This blocks
    # "DNS rebinding": a malicious website pointing its own domain name at
    # 127.0.0.1 so the browser treats our dashboard as part of that site.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    # Create the table now if the proxy hasn't run yet, so the page works anyway.
    db.init_db(db_path).close()
    return app
