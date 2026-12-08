"""The whole system at once, the way it's used for real, but in one process:

    agent (an MCP Client) -> agentgate's MCP server -> AgentGate -> demo server
                                                          |
    a human, using the dashboard's HTTP API  <-> the same SQLite file

The other test files check each piece on its own. This one checks that the
pieces fit together: the real MCP wiring (build_server), the example policy
file, approvals and undo done through the dashboard, all on one database.
"""

from pathlib import Path

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from agentgate import approvals, db
from agentgate.dashboard.app import create_app
from agentgate.demo_server import create_server
from agentgate.policy import load_policy
from agentgate.proxy import AgentGate, build_server

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parent.parent
PAGE_HEADERS = {"X-Agentgate": "1"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(approvals, "POLL_INTERVAL_SECONDS", 0.01)


@pytest.fixture
def workspace(tmp_path):
    return tmp_path / "workspace"


@pytest.fixture
def dashboard(tmp_path):
    return TestClient(
        create_app(tmp_path / "agentgate.db", allowed_hosts=["testserver"])
    )


@pytest.fixture
async def agent(tmp_path, workspace):
    """An MCP client connected to agentgate, which is in front of the demo server."""
    policy = load_policy(REPO_ROOT / "policy.example.yaml")
    # The example says `workspace: demo_workspace`; point it at the test's folder.
    policy = policy.model_copy(update={"workspace": str(workspace)})
    conn = db.init_db(tmp_path / "agentgate.db")

    async with Client(create_server(workspace)) as upstream:
        gate = AgentGate(upstream, conn, policy)
        async with Client(build_server(gate, upstream.instructions)) as client:
            yield client
    conn.close()


async def human_clicks(
    dashboard: TestClient, action: str
) -> dict:
    """Wait for a pending call to show up in the dashboard, then click a button.

    TestClient is not async, so each request runs in a worker thread
    (anyio.to_thread) to avoid blocking the agent's call while it waits.
    """
    with anyio.fail_after(5):
        while True:
            response = await anyio.to_thread.run_sync(dashboard.get, "/api/calls")
            pending = [c for c in response.json() if c["status"] == "pending"]
            if pending:
                break
            await anyio.sleep(0.01)
    url = f"/api/calls/{pending[0]['id']}/{action}"
    response = await anyio.to_thread.run_sync(
        lambda: dashboard.post(url, headers=PAGE_HEADERS)
    )
    assert response.status_code == 200
    return response.json()


def text(result) -> str:
    return result.content[0].text


async def test_agent_sees_the_upstream_tools(agent):
    tools = await agent.list_tools()
    assert {t.name for t in tools.tools} == {
        "list_files",
        "read_file",
        "write_file",
        "delete_file",
        "send_email",
        "pay_invoice",
    }


async def test_a_session_with_every_kind_of_decision(agent, dashboard, workspace):
    # Allowed, with an undo copy: writes go straight through.
    assert not (
        await agent.call_tool("write_file", {"path": "notes.txt", "content": "v1"})
    ).is_error
    assert not (
        await agent.call_tool("write_file", {"path": "notes.txt", "content": "v2"})
    ).is_error

    # Denied: never reaches the server.
    result = await agent.call_tool(
        "send_email", {"to": "a@b.c", "subject": "s", "body": "b"}
    )
    assert result.is_error and "blocked by policy" in text(result)

    # A small payment is allowed; a big one waits for a human, who approves it.
    assert not (
        await agent.call_tool("pay_invoice", {"invoice_id": "A", "amount": 50})
    ).is_error
    async with anyio.create_task_group() as tg:
        tg.start_soon(human_clicks, dashboard, "approve")
        result = await agent.call_tool(
            "pay_invoice", {"invoice_id": "B", "amount": 500}
        )
    assert "Paid 500.00" in text(result)

    # Deleting needs approval too; this time the human says no.
    async with anyio.create_task_group() as tg:
        tg.start_soon(human_clicks, dashboard, "reject")
        result = await agent.call_tool("delete_file", {"path": "notes.txt"})
    assert result.is_error and "rejected" in text(result)
    assert (workspace / "notes.txt").read_text() == "v2"

    # Undo the second write from the dashboard: the file goes back to v1.
    calls = dashboard.get("/api/calls").json()
    second_write = [c for c in calls if c["tool"] == "write_file"][0]  # newest first
    assert second_write["undo"]["state"] == "available"
    response = dashboard.post(
        f"/api/calls/{second_write['id']}/undo", headers=PAGE_HEADERS
    )
    assert response.status_code == 200
    assert (workspace / "notes.txt").read_text() == "v1"

    # Every call is in the log, with the outcome the agent saw.
    statuses = [
        (c["tool"], c["status"]) for c in reversed(dashboard.get("/api/calls").json())
    ]
    assert statuses == [
        ("write_file", "completed"),
        ("write_file", "completed"),
        ("send_email", "denied"),
        ("pay_invoice", "completed"),
        ("pay_invoice", "completed"),
        ("delete_file", "rejected"),
    ]
