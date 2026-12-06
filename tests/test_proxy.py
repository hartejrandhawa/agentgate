"""Check that every call through the proxy lands in the call log.

No subprocesses here: the MCP Client can connect to a server object
in-process, so the "upstream" is the demo server running inside the test.
That keeps the tests fast and their failures easy to read.
"""

import json

import pytest
from mcp import Client
from mcp.types import CallToolRequestParams

from agentgate import db
from agentgate.demo_server import create_server
from agentgate.proxy import AgentGate

# Run the `async def` tests below with anyio (installed with the MCP SDK).
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    """Use asyncio, the event loop the real proxy runs on."""
    return "asyncio"


@pytest.fixture
def conn(tmp_path):
    connection = db.init_db(tmp_path / "test.db")
    yield connection
    connection.close()


@pytest.fixture
async def gate(tmp_path, conn):
    """An AgentGate wired to an in-process demo server and the test database."""
    demo = create_server(tmp_path / "workspace")
    async with Client(demo) as upstream:
        yield AgentGate(upstream, conn)


async def call(gate: AgentGate, tool: str, args: dict):
    """Send one tool call through the proxy, the way the MCP server would."""
    # The request context isn't used by call_tool, so None is fine here.
    params = CallToolRequestParams(name=tool, arguments=args)
    return await gate.call_tool(None, params)  # type: ignore[arg-type]


async def test_successful_call_is_logged(gate, conn):
    result = await call(gate, "write_file", {"path": "a.txt", "content": "hi"})
    assert not result.is_error

    [row] = db.recent_calls(conn)  # exactly one row, or this line fails
    assert row["tool"] == "write_file"
    assert json.loads(row["args_json"]) == {"path": "a.txt", "content": "hi"}
    assert row["status"] == "completed"
    assert row["is_error"] == 0
    assert row["duration_ms"] >= 0
    assert "Wrote 2 characters" in row["result_json"]


async def test_tool_error_is_logged_as_completed_with_is_error(gate, conn):
    # The tool ran and said "no": the call completed, but with an error.
    result = await call(gate, "read_file", {"path": "missing.txt"})
    assert result.is_error

    [row] = db.recent_calls(conn)
    assert row["status"] == "completed"
    assert row["is_error"] == 1
    assert "File not found" in row["result_json"]


async def test_logged_result_matches_what_the_agent_got(gate, conn):
    result = await call(gate, "pay_invoice", {"invoice_id": "INV-1", "amount": 42.5})

    [row] = db.recent_calls(conn)
    logged = json.loads(row["result_json"])
    # mode="json" turns the model into plain dicts/lists/strings, the same
    # shape json.loads gives us back.
    assert logged == result.model_dump(mode="json", by_alias=True, exclude_none=True)


async def test_every_call_gets_its_own_row(gate, conn):
    await call(gate, "write_file", {"path": "a.txt", "content": "x"})
    await call(gate, "list_files", {})
    await call(gate, "delete_file", {"path": "a.txt"})

    tools = [row["tool"] for row in db.recent_calls(conn)]
    assert tools == ["delete_file", "list_files", "write_file"]  # newest first
