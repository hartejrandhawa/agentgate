"""Tests for waiting on a human decision (agentgate/approvals.py)."""

import anyio
import pytest

from agentgate import approvals, db

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(approvals, "POLL_INTERVAL_SECONDS", 0.01)


@pytest.fixture
def conn(tmp_path):
    connection = db.init_db(tmp_path / "test.db")
    yield connection
    connection.close()


@pytest.fixture
def pending_id(conn):
    """A call that is waiting for approval."""
    call_id = db.insert_call(conn, "pay_invoice", {"amount": 500})
    db.mark_pending(conn, call_id, timeout=60)
    return call_id


async def decide_after(conn, call_id, decision, delay):
    await anyio.sleep(delay)
    db.decide_pending(conn, call_id, decision)


@pytest.mark.parametrize("decision", ["approved", "rejected"])
async def test_returns_the_humans_decision(conn, pending_id, decision):
    async with anyio.create_task_group() as tg:
        tg.start_soon(decide_after, conn, pending_id, decision, 0.05)
        outcome = await approvals.wait_for_decision(conn, pending_id, timeout=5)

    assert outcome == decision


async def test_decision_made_before_waiting_is_seen_straight_away(conn, pending_id):
    db.decide_pending(conn, pending_id, "approved")
    assert await approvals.wait_for_decision(conn, pending_id, timeout=5) == "approved"


async def test_times_out_and_records_it(conn, pending_id):
    outcome = await approvals.wait_for_decision(conn, pending_id, timeout=0.1)

    assert outcome == "timed_out"
    assert db.get_call(conn, pending_id)["status"] == "timed_out"


async def test_a_click_after_the_timeout_changes_nothing(conn, pending_id):
    await approvals.wait_for_decision(conn, pending_id, timeout=0.05)

    # The human clicks Approve too late: the conditional update refuses it.
    assert db.decide_pending(conn, pending_id, "approved") is False
    assert db.get_call(conn, pending_id)["status"] == "timed_out"


async def test_last_moment_click_wins_over_the_timeout(conn, pending_id, monkeypatch):
    # Simulate the race: the human approves in the instant between the
    # proxy noticing the deadline has passed and it writing "timed_out".
    real_resolve = db.resolve_pending

    def click_then_resolve(conn, call_id, new_status):
        if new_status == "timed_out":
            db.decide_pending(conn, call_id, "approved")  # the click lands first
        return real_resolve(conn, call_id, new_status)

    monkeypatch.setattr(db, "resolve_pending", click_then_resolve)
    outcome = await approvals.wait_for_decision(conn, pending_id, timeout=0)

    assert outcome == "approved"
    assert db.get_call(conn, pending_id)["status"] == "approved"


async def test_cancelled_wait_closes_the_call(conn, pending_id):
    # move_on_after cancels whatever is inside it after 0.05 s, like the
    # agent giving up on the request.
    with anyio.move_on_after(0.05):
        await approvals.wait_for_decision(conn, pending_id, timeout=5)

    assert db.get_call(conn, pending_id)["status"] == "cancelled"
