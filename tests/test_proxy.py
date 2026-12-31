"""End-to-end tests for the proxy: the call log, the policy, approvals and undo.

No subprocesses here: the MCP Client can connect to a server object
in-process, so the "upstream" is the demo server running inside the test.
That keeps the tests fast and their failures easy to read.
"""

import json

import anyio
import pytest
from mcp import Client
from mcp.types import CallToolRequestParams

from agentgate import approvals, db, proxy, snapshots
from agentgate.demo_server import create_server
from agentgate.policy import Policy
from agentgate.proxy import NOTE_FIELD, AgentGate, build_server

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
def policy():
    """Allow everything. TestPolicyEnforcement below swaps in a stricter one."""
    return Policy(default="allow")


@pytest.fixture
async def gate(tmp_path, conn, policy):
    """An AgentGate wired to an in-process demo server, the test DB and a policy."""
    demo = create_server(tmp_path / "workspace")
    async with Client(demo) as upstream:
        yield AgentGate(upstream, conn, policy)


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


class TestPolicyEnforcement:
    """The proxy obeys the policy and records each decision."""

    # A fixture defined inside a class replaces the module-level fixture of
    # the same name, for the tests in this class only. So here `gate` is
    # built with this policy instead of the allow-everything one.
    @pytest.fixture
    def policy(self):
        return Policy.model_validate(
            {
                "default": "allow",
                # Short, so the timeout test doesn't take five minutes.
                "approval_timeout_seconds": 0.3,
                "tools": {
                    "send_email": {"action": "deny"},
                    "pay_invoice": {
                        "action": "allow",
                        "rules": [
                            {
                                "when": {"arg": "amount", "op": ">", "value": 100},
                                "action": "require_approval",
                            }
                        ],
                    },
                },
            }
        )

    async def test_denied_call_never_reaches_upstream(self, gate, conn):
        result = await call(gate, "send_email", {"to": "a@b.c", "subject": "s", "body": "b"})

        assert result.is_error
        assert "blocked by policy" in result.content[0].text  # type: ignore[union-attr]
        [row] = db.recent_calls(conn)
        assert row["status"] == "denied"
        assert row["decision"] == "deny"
        assert row["rule"] == "tools.send_email"
        assert row["duration_ms"] is None  # never forwarded

    async def test_small_payment_goes_through(self, gate, conn):
        result = await call(gate, "pay_invoice", {"invoice_id": "INV-1", "amount": 50})

        assert not result.is_error
        [row] = db.recent_calls(conn)
        assert row["status"] == "completed"
        assert row["decision"] == "allow"
        assert row["rule"] == "tools.pay_invoice"

    # autouse=True: every test in this class gets this fixture without asking.
    @pytest.fixture(autouse=True)
    def fast_polling(self, monkeypatch):
        """Check for decisions every 0.01 s instead of 0.5 s, to keep tests quick.

        monkeypatch changes the value for one test and puts it back afterwards.
        """
        monkeypatch.setattr(approvals, "POLL_INTERVAL_SECONDS", 0.01)

    async def test_large_payment_goes_through_when_approved(self, gate, conn):
        # Two things at once, like real life: the proxy waits for a decision
        # while a "human" (the decide_when_pending task) approves it.
        async with anyio.create_task_group() as tg:
            tg.start_soon(decide_when_pending, conn, "approved")
            result = await call(gate, "pay_invoice", {"invoice_id": "INV-2", "amount": 500})

        assert not result.is_error
        assert "Paid 500.00" in result.content[0].text  # type: ignore[union-attr]
        [row] = db.recent_calls(conn)
        assert row["status"] == "completed"
        assert row["decision"] == "require_approval"
        assert row["rule"].startswith("tools.pay_invoice.rules[0]")

    async def test_large_payment_is_blocked_when_rejected(self, gate, conn):
        async with anyio.create_task_group() as tg:
            tg.start_soon(decide_when_pending, conn, "rejected")
            result = await call(gate, "pay_invoice", {"invoice_id": "INV-2", "amount": 500})

        assert result.is_error
        assert "rejected by a human" in result.content[0].text  # type: ignore[union-attr]
        [row] = db.recent_calls(conn)
        assert row["status"] == "rejected"
        assert row["duration_ms"] is None  # never forwarded

    async def test_agent_is_told_the_reviewers_note(self, gate, conn):
        async with anyio.create_task_group() as tg:
            tg.start_soon(decide_when_pending, conn, "rejected", "use INV-5 instead")
            result = await call(gate, "pay_invoice", {"invoice_id": "INV-2", "amount": 500})

        assert result.content[0].text == (  # type: ignore[union-attr]
            "agentgate: pay_invoice was rejected by a human reviewer, "
            "who said: use INV-5 instead"
        )

    async def test_large_payment_times_out_when_nobody_decides(self, gate, conn):
        result = await call(gate, "pay_invoice", {"invoice_id": "INV-2", "amount": 500})

        assert result.is_error
        text = result.content[0].text  # type: ignore[union-attr]
        assert "nobody approved it" in text
        # The agent can't see the dashboard, so it has to be told that's the place.
        assert "in the agentgate dashboard" in text
        [row] = db.recent_calls(conn)
        assert row["status"] == "timed_out"

    async def test_other_calls_keep_working_while_one_waits(self, gate, conn):
        results = {}

        async def big_payment():
            results["pay"] = await call(gate, "pay_invoice", {"invoice_id": "I", "amount": 500})

        async with anyio.create_task_group() as tg:
            tg.start_soon(big_payment)
            await wait_until_pending(conn)
            # The payment is waiting. A different call still goes straight through.
            results["list"] = await call(gate, "list_files", {})
            assert "pay" not in results  # still waiting
            [pending] = [r for r in db.recent_calls(conn) if r["status"] == "pending"]
            db.decide_pending(conn, pending["id"], "approved")

        assert not results["list"].is_error
        assert not results["pay"].is_error

    @pytest.mark.parametrize("sneaky_amount", ["500", "NaN", "lots", True])
    async def test_odd_amounts_cannot_sneak_past_the_rule(self, gate, conn, sneaky_amount):
        # Without a policy, the demo server pays "500" as 500.00 and even
        # pays "NaN". Through the proxy, none of these may go through
        # without a human: "500" waits for approval (and times out here),
        # the rest are denied outright.
        result = await call(gate, "pay_invoice", {"invoice_id": "X", "amount": sneaky_amount})

        assert result.is_error
        [row] = db.recent_calls(conn)
        assert row["status"] in ("denied", "timed_out")

    async def test_unlisted_tool_uses_the_default(self, gate, conn):
        await call(gate, "list_files", {})

        [row] = db.recent_calls(conn)
        assert row["decision"] == "allow"
        assert row["rule"] == "default"


async def wait_until_pending(conn) -> int:
    """Wait for a call to show up as pending, and return its id."""
    # fail_after: give up (and fail the test) if this takes more than 5 s,
    # so a bug makes the test fail instead of hang forever.
    with anyio.fail_after(5):
        while True:
            for row in db.recent_calls(conn):
                if row["status"] == "pending":
                    return row["id"]
            await anyio.sleep(0.01)


async def decide_when_pending(conn, decision: str, note: str | None = None) -> None:
    """Play the human at the dashboard: wait for a pending call, then decide."""
    call_id = await wait_until_pending(conn)
    assert db.decide_pending(conn, call_id, decision, note)


class TestUndo:
    """Calls to tools with `undo:` save a copy that can be restored later."""

    @pytest.fixture
    def policy(self, tmp_path):
        # Same folder the `gate` fixture gives the demo server as its workspace.
        return Policy.model_validate(
            {
                "default": "allow",
                "workspace": str(tmp_path / "workspace"),
                "tools": {
                    "write_file": {
                        "action": "allow",
                        "undo": {"type": "file", "path_arg": "path"},
                    },
                    "delete_file": {
                        "action": "allow",
                        "undo": {"type": "file", "path_arg": "path"},
                    },
                },
            }
        )

    async def test_workspace_is_logged_for_the_dashboard(self, gate, conn, tmp_path):
        await call(gate, "list_files", {})
        [row] = db.recent_calls(conn)
        assert row["workspace"] == str((tmp_path / "workspace").resolve())

    async def test_overwrite_then_undo(self, gate, conn, tmp_path):
        notes = tmp_path / "workspace" / "notes.txt"
        await call(gate, "write_file", {"path": "notes.txt", "content": "first"})
        await call(gate, "write_file", {"path": "notes.txt", "content": "second"})
        assert notes.read_text() == "second"

        second_id = db.recent_calls(conn)[0]["id"]
        snapshots.restore_snapshot(conn, second_id)
        assert notes.read_text() == "first"

    async def test_delete_then_undo(self, gate, conn, tmp_path):
        notes = tmp_path / "workspace" / "notes.txt"
        await call(gate, "write_file", {"path": "notes.txt", "content": "keep me"})
        await call(gate, "delete_file", {"path": "notes.txt"})
        assert not notes.exists()

        delete_id = db.recent_calls(conn)[0]["id"]
        snapshots.restore_snapshot(conn, delete_id)
        assert notes.read_text() == "keep me"

    async def test_tool_error_leaves_nothing_to_undo(self, gate, conn):
        # The demo server refuses this path, so nothing changed.
        result = await call(gate, "write_file", {"path": "../escape.txt", "content": "x"})
        assert result.is_error

        call_id = db.recent_calls(conn)[0]["id"]
        with pytest.raises(snapshots.UndoError):
            snapshots.restore_snapshot(conn, call_id)

    async def test_tools_without_undo_get_no_snapshot(self, gate, conn):
        await call(gate, "send_email", {"to": "a@b.c", "subject": "s", "body": "b"})

        call_id = db.recent_calls(conn)[0]["id"]
        assert db.get_snapshot(conn, call_id) is None


class TestUndoThroughAPattern:
    """`undo:` on a pattern entry (e.g. "*_file") applies to every tool it matches."""

    @pytest.fixture
    def policy(self, tmp_path):
        return Policy.model_validate(
            {
                "default": "allow",
                "workspace": str(tmp_path / "workspace"),
                "tools": {
                    "*_file": {
                        "action": "allow",
                        "undo": {"type": "file", "path_arg": "path"},
                    },
                },
            }
        )

    async def test_write_matched_by_a_pattern_can_be_undone(self, gate, conn, tmp_path):
        notes = tmp_path / "workspace" / "notes.txt"
        await call(gate, "write_file", {"path": "notes.txt", "content": "first"})
        await call(gate, "write_file", {"path": "notes.txt", "content": "second"})

        row = db.recent_calls(conn)[0]
        assert row["rule"] == "tools.*_file"
        assert db.get_snapshot(conn, row["id"]) is not None
        snapshots.restore_snapshot(conn, row["id"])
        assert notes.read_text() == "first"


class TestAgentIsToldAboutUndo:
    """After a human undoes a call, the agent hears about it with its next result."""

    # Same policy as TestUndo: write_file and delete_file can be undone.
    policy = TestUndo.policy

    @staticmethod
    def texts(result) -> str:
        return "\n".join(block.text for block in result.content)

    async def test_told_once_with_the_next_call(self, gate, conn):
        await gate.list_tools(None, None)  # every client does this first
        await call(gate, "write_file", {"path": "notes.txt", "content": "first"})
        await call(gate, "write_file", {"path": "notes.txt", "content": "second"})
        undone_id = db.recent_calls(conn)[0]["id"]
        snapshots.restore_snapshot(conn, undone_id)

        told = await call(gate, "read_file", {"path": "notes.txt"})
        assert "first" in self.texts(told)  # the tool's own answer is still there
        assert (
            f"a human undid your earlier write_file call on notes.txt (#{undone_id} in "
            "the agentgate dashboard), so the file is back to how it was before that call"
        ) in self.texts(told)

        # What's in the log is what the agent got, note included.
        [row] = db.recent_calls(conn, limit=1)
        assert json.loads(row["result_json"]) == told.model_dump(
            mode="json", by_alias=True, exclude_none=True
        )

        # Once is enough.
        again = await call(gate, "read_file", {"path": "notes.txt"})
        assert "undid" not in self.texts(again)

    async def test_undoing_a_new_file_says_it_is_gone(self, gate, conn):
        await call(gate, "write_file", {"path": "new.txt", "content": "x"})
        snapshots.restore_snapshot(conn, db.recent_calls(conn)[0]["id"])

        # A failed call carries the note too: "File not found" now makes sense.
        told = await call(gate, "read_file", {"path": "new.txt"})
        assert told.is_error
        assert "so the file, which that call created, is gone again" in self.texts(told)

    async def test_nothing_is_said_when_nothing_was_undone(self, gate):
        await call(gate, "write_file", {"path": "notes.txt", "content": "x"})
        result = await call(gate, "read_file", {"path": "notes.txt"})
        assert len(result.content) == 1
        assert NOTE_FIELD not in result.structured_content

    async def test_another_agents_undo_is_not_mentioned(self, gate, conn, policy):
        await call(gate, "write_file", {"path": "notes.txt", "content": "x"})
        snapshots.restore_snapshot(conn, db.recent_calls(conn)[0]["id"])

        # A second proxy on the same database file, serving a different agent.
        other = AgentGate(gate.upstream, conn, policy)
        result = await call(other, "list_files", {})
        assert "undid" not in self.texts(result)

    async def test_clients_that_check_the_schema_accept_the_note(self, gate, conn):
        # Claude Code shows the model only the structured copy of a result, if
        # there is one, and refuses fields the tool's schema doesn't allow. The
        # SDK's client checks the same way, so a real client is the best test.
        async with Client(build_server(gate)) as agent:
            await agent.list_tools()
            await agent.call_tool("write_file", {"path": "notes.txt", "content": "x"})
            snapshots.restore_snapshot(conn, db.recent_calls(conn)[0]["id"])
            told = await agent.call_tool("list_files", {})

        assert not told.is_error
        assert "undid your earlier write_file" in told.structured_content[NOTE_FIELD]

    async def test_note_waits_for_a_result_that_can_carry_it(self, gate, conn):
        # Without tools/list, no schema has been widened, so the note would
        # break a structured result. An error has none, so it carries the note.
        await call(gate, "write_file", {"path": "notes.txt", "content": "x"})
        snapshots.restore_snapshot(conn, db.recent_calls(conn)[0]["id"])

        quiet = await call(gate, "list_files", {})
        assert "undid" not in self.texts(quiet)
        told = await call(gate, "read_file", {"path": "missing.txt"})
        assert "undid" in self.texts(told)

    async def test_tool_without_a_schema_can_carry_the_note(self, gate, monkeypatch):
        # Structured results are allowed without a schema: nothing to break then.
        listed = await gate.upstream.list_tools()
        bare = [t.model_copy(update={"output_schema": None}) for t in listed.tools]

        async def list_without_schemas(cursor=None):
            return listed.model_copy(update={"tools": bare})

        monkeypatch.setattr(gate.upstream, "list_tools", list_without_schemas)
        assert (await gate.list_tools(None, None)).tools == bare  # nothing to widen
        assert gate.takes_note == {t.name for t in bare}

    async def test_only_the_latest_changes_are_remembered(self, gate, monkeypatch):
        monkeypatch.setattr(proxy, "MAX_UNDOABLE", 2)
        for _ in range(4):
            await call(gate, "write_file", {"path": "notes.txt", "content": "x"})
        assert list(gate.undoable) == [3, 4]

    async def test_tool_list_only_gains_the_optional_note(self, gate):
        before = {t.name: t for t in (await gate.upstream.list_tools()).tools}
        after = {t.name: t for t in (await gate.list_tools(None, None)).tools}
        assert after.keys() == before.keys()
        for name, tool in after.items():
            assert tool.output_schema["properties"].pop(NOTE_FIELD)["type"] == "string"
            assert tool == before[name]


async def test_agentgate_introduces_itself_before_the_upstream_hints(gate):
    async with Client(build_server(gate, "Use list_files first.")) as agent:
        assert agent.instructions == f"{proxy.INTRODUCTION}\n\nUse list_files first."
    async with Client(build_server(gate)) as agent:
        assert agent.instructions == proxy.INTRODUCTION


async def test_tool_list_is_unchanged_without_undo_in_the_policy(gate):
    assert await gate.list_tools(None, None) == await gate.upstream.list_tools()
