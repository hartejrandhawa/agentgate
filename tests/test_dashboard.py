"""Tests for the dashboard's web API (agentgate/dashboard/app.py).

TestClient calls the app directly, as if it were a browser, without
starting a real server or opening a port.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from agentgate import db, snapshots
from agentgate.dashboard.app import create_app

# Headers the dashboard page sends with every button click.
PAGE_HEADERS = {"X-Agentgate": "1"}


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


@pytest.fixture
def conn(db_path):
    """The proxy's side: a connection to the same file the dashboard reads."""
    connection = db.init_db(db_path)
    yield connection
    connection.close()


@pytest.fixture
def client(db_path, conn):
    # TestClient sends "Host: testserver", so allow that name in tests.
    return TestClient(create_app(db_path, allowed_hosts=["testserver"]))


@pytest.fixture
def pending_id(conn):
    call_id = db.insert_call(
        conn, "pay_invoice", {"invoice_id": "INV-2", "amount": 500}
    )
    db.set_decision(conn, call_id, "require_approval", "tools.pay_invoice.rules[0]")
    db.mark_pending(conn, call_id, timeout=60)
    return call_id


def test_page_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "<title>agentgate</title>" in response.text


def test_list_calls_newest_first_with_decoded_json(client, conn):
    db.insert_call(conn, "list_files", {})
    second = db.insert_call(conn, "read_file", {"path": "a.txt"})
    db.finish_call(
        conn,
        second,
        status="completed",
        result_json='{"content": [{"type": "text", "text": "hi"}]}',
        is_error=False,
        duration_ms=3.0,
    )

    calls = client.get("/api/calls").json()
    assert [c["tool"] for c in calls] == ["read_file", "list_files"]
    assert calls[0]["args"] == {"path": "a.txt"}  # an object, not a JSON string
    assert calls[0]["result"]["content"][0]["text"] == "hi"
    assert calls[0]["is_error"] is False
    assert calls[1]["result"] is None


def test_limit_is_checked(client):
    assert client.get("/api/calls?limit=0").status_code == 422
    assert client.get("/api/calls?limit=abc").status_code == 422


@pytest.mark.parametrize(
    ("action", "status"), [("approve", "approved"), ("reject", "rejected")]
)
def test_approve_and_reject(client, conn, pending_id, action, status):
    response = client.post(f"/api/calls/{pending_id}/{action}", headers=PAGE_HEADERS)

    assert response.status_code == 200
    assert response.json()["status"] == status
    assert db.get_call(conn, pending_id)["status"] == status


@pytest.mark.parametrize(
    ("sent", "saved"), [("  use INV-5 instead ", "use INV-5 instead"), ("   ", None), ("", None)]
)
def test_reject_with_a_note(client, conn, pending_id, sent, saved):
    response = client.post(
        f"/api/calls/{pending_id}/reject", headers=PAGE_HEADERS, json={"note": sent}
    )
    assert response.status_code == 200
    assert response.json()["note"] == saved
    assert db.get_call(conn, pending_id)["note"] == saved


def test_overlong_note_is_refused_and_decides_nothing(client, conn, pending_id):
    response = client.post(
        f"/api/calls/{pending_id}/reject", headers=PAGE_HEADERS, json={"note": "x" * 501}
    )
    assert response.status_code == 422
    assert db.get_call(conn, pending_id)["status"] == "pending"


def test_deciding_twice_is_a_conflict(client, pending_id):
    client.post(f"/api/calls/{pending_id}/approve", headers=PAGE_HEADERS)
    response = client.post(f"/api/calls/{pending_id}/reject", headers=PAGE_HEADERS)

    assert response.status_code == 409
    assert "no longer pending (it is approved)" in response.json()["detail"]


def test_click_after_timeout_is_a_conflict(client, conn, pending_id):
    db.resolve_pending(conn, pending_id, "timed_out")
    response = client.post(f"/api/calls/{pending_id}/approve", headers=PAGE_HEADERS)
    assert response.status_code == 409
    assert db.get_call(conn, pending_id)["status"] == "timed_out"


@pytest.fixture
def orphan_id(conn, pending_id):
    """A call whose proxy was killed while it waited: the deadline has passed,
    but nobody was left to move it out of "pending"."""
    db.mark_pending(conn, pending_id, timeout=-1)
    return pending_id


def test_orphaned_call_is_shown_as_expired(client, conn, orphan_id):
    [call] = client.get("/api/calls").json()
    assert call["status"] == "expired"
    # Looking at the list doesn't change the log.
    assert db.get_call(conn, orphan_id)["status"] == "pending"


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_orphaned_call_cannot_be_decided(client, conn, orphan_id, action):
    response = client.post(f"/api/calls/{orphan_id}/{action}", headers=PAGE_HEADERS)
    assert response.status_code == 409
    assert "has expired" in response.json()["detail"]
    assert db.get_call(conn, orphan_id)["status"] == "pending"


def test_waiting_call_comes_with_its_deadline(client, pending_id):
    # The page counts down to this.
    [call] = client.get("/api/calls").json()
    assert call["status"] == "pending"
    assert call["expires_at"] > call["ts"]


def test_unknown_call_is_404(client):
    assert (
        client.post("/api/calls/9999/approve", headers=PAGE_HEADERS).status_code == 404
    )


def test_post_without_the_page_header_is_refused(client, conn, pending_id):
    # What a malicious website could send from your browser (CSRF).
    response = client.post(f"/api/calls/{pending_id}/approve")
    assert response.status_code == 403
    assert db.get_call(conn, pending_id)["status"] == "pending"


def test_unknown_host_name_is_refused(db_path):
    # The real app only answers to 127.0.0.1 / localhost (DNS rebinding guard).
    client = TestClient(create_app(db_path))
    assert client.get("/api/calls", headers={"Host": "evil.example"}).status_code == 400
    assert (
        client.get("/api/calls", headers={"Host": "127.0.0.1:8765"}).status_code == 200
    )


def test_dashboard_works_before_the_proxy_has_run(tmp_path):
    client = TestClient(create_app(tmp_path / "new.db", allowed_hosts=["testserver"]))
    assert client.get("/api/calls").json() == []


def test_overlapping_requests_all_work(db_path, conn):
    # Two open tabs, or a click during a refresh. FastAPI then uses several
    # threads, which SQLite connections refuse by default (see get_conn).
    # `with` keeps one event loop for all the requests, like the real server;
    # without it each request gets its own loop and never shares threads.
    app = create_app(db_path, allowed_hosts=["testserver"])
    with TestClient(app, raise_server_exceptions=False) as client:
        with ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(lambda _: client.get("/api/calls").status_code, range(200)))
    assert codes == [200] * 200


# --- undo ---------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


def write_through_proxy(conn, workspace, path, content):
    """Do what the proxy does around a write_file call that has `undo:`."""
    call_id = db.insert_call(conn, "write_file", {"path": path, "content": content})
    snapshots.take_snapshot(conn, call_id, workspace, "path", {"path": path})
    (workspace / path).write_text(content)
    snapshots.record_after(conn, call_id)
    db.finish_call(
        conn, call_id, status="completed", result_json="{}", is_error=False, duration_ms=1.0
    )
    return call_id


def undo_state(client, call_id):
    [call] = [c for c in client.get("/api/calls").json() if c["id"] == call_id]
    return call["undo"]


def test_undo_restores_the_file(client, conn, workspace):
    (workspace / "notes.txt").write_text("before")
    call_id = write_through_proxy(conn, workspace, "notes.txt", "after")
    assert undo_state(client, call_id) == {"state": "available", "reason": None}

    response = client.post(f"/api/calls/{call_id}/undo", headers=PAGE_HEADERS)

    assert response.status_code == 200
    assert "restored notes.txt" in response.json()["message"]
    assert (workspace / "notes.txt").read_text() == "before"
    assert undo_state(client, call_id)["state"] == "undone"


def test_undo_twice_is_a_conflict(client, conn, workspace):
    call_id = write_through_proxy(conn, workspace, "new.txt", "x")
    client.post(f"/api/calls/{call_id}/undo", headers=PAGE_HEADERS)

    response = client.post(f"/api/calls/{call_id}/undo", headers=PAGE_HEADERS)
    assert response.status_code == 409
    assert "already been undone" in response.json()["detail"]


def test_undo_after_a_later_change_is_a_conflict(client, conn, workspace):
    first = write_through_proxy(conn, workspace, "notes.txt", "v1")
    write_through_proxy(conn, workspace, "notes.txt", "v2")

    response = client.post(f"/api/calls/{first}/undo", headers=PAGE_HEADERS)
    assert response.status_code == 409
    assert (workspace / "notes.txt").read_text() == "v2"


def test_calls_without_a_snapshot_are_not_reversible(client, conn):
    call_id = db.insert_call(conn, "send_email", {"to": "a@b.c"})
    assert undo_state(client, call_id) == {"state": "none", "reason": None}
    assert client.post(f"/api/calls/{call_id}/undo", headers=PAGE_HEADERS).status_code == 404


def test_skipped_snapshot_explains_why(client, conn, workspace):
    call_id = db.insert_call(conn, "write_file", {"path": "../x"})
    snapshots.take_snapshot(conn, call_id, workspace, "path", {"path": "../x"})

    state = undo_state(client, call_id)
    assert state["state"] == "unavailable"
    assert "outside the workspace" in state["reason"]


def test_undo_needs_the_page_header(client, conn, workspace):
    (workspace / "notes.txt").write_text("before")
    call_id = write_through_proxy(conn, workspace, "notes.txt", "after")

    assert client.post(f"/api/calls/{call_id}/undo").status_code == 403
    assert (workspace / "notes.txt").read_text() == "after"
