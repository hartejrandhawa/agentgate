"""Waiting for a human to approve or reject a call.

The proxy and the dashboard are separate processes, and the SQLite file is
the only thing they share. So the handoff works like this:

    proxy:      marks the call "pending", then checks its status every 0.5 s
    dashboard:  a human clicks Approve or Reject, which changes the status
    proxy:      sees the new status and carries on (or gives up at the timeout)

Checking over and over like this is called *polling*. It's simple and
needs nothing beyond the database. The cost is up to half a second of
delay after a click, which nobody will notice.
"""

import logging
import sqlite3
import time
from typing import Literal

import anyio

from agentgate import db

logger = logging.getLogger("agentgate.approvals")

# How often to check the database. A module-level constant so tests can
# shrink it (with pytest's monkeypatch) and run fast.
POLL_INTERVAL_SECONDS = 0.5

Outcome = Literal["approved", "rejected", "timed_out"]


async def wait_for_decision(
    conn: sqlite3.Connection, call_id: int, timeout: float
) -> Outcome:
    """Wait until the call is approved or rejected, or `timeout` seconds pass.

    The call must already be marked "pending".
    """
    # time.monotonic() only ever moves forward, so it's the right clock
    # for deadlines (the wall clock can jump if the system time changes).
    deadline = time.monotonic() + timeout
    finished = False
    try:
        while True:
            row = db.get_call(conn, call_id)
            status = row["status"] if row else None
            if status in ("approved", "rejected"):
                finished = True
                return status

            if time.monotonic() >= deadline:
                if db.resolve_pending(conn, call_id, "timed_out"):
                    finished = True
                    return "timed_out"
                # resolve_pending refused: a human clicked at the very last
                # moment, so the status is no longer "pending". Go round once
                # more and return what they chose.
                continue

            # `await` hands control back to the event loop while we wait, so
            # other calls through the proxy keep working in the meantime.
            # (time.sleep would freeze everything.)
            await anyio.sleep(POLL_INTERVAL_SECONDS)
    finally:
        # We get here without `finished` set if the wait was cancelled, for
        # example because the agent stopped waiting or the proxy shut down.
        # Close the call, so the dashboard doesn't keep offering an Approve
        # button for a call nobody is waiting on any more.
        if not finished and db.resolve_pending(conn, call_id, "cancelled"):
            logger.info("#%d: stopped waiting for approval (cancelled)", call_id)
