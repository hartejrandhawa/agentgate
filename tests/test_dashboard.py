"""Tests for the dashboard's web API (agentgate/dashboard/app.py).

TestClient calls the app directly, as if it were a browser, without
starting a real server or opening a port.
"""

import pytest
from fastapi.testclient import TestClient

from agentgate import db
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
    db.mark_pending(conn, call_id)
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
