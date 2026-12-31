"""The agentgate proxy: sits between an agent and a real MCP server.

    agent (e.g. Claude Code) --stdio--> agentgate --stdio--> upstream MCP server

To the agent, agentgate *is* the tool server: it offers the upstream
server's tools under the same names. Every call goes through
AgentGate.call_tool before it reaches the upstream server. There it:
  1. records the call in the SQLite call log (db.py)
  2. checks it against the policy (policy.py)
  3. waits for a human, if the policy asks for approval (approvals.py)
  4. saves an undo copy of a file that's about to change (snapshots.py)
  5. forwards it, and records the result
On the way back, it tells the agent if a human has undone one of its calls.
"""

import logging
import os
import sqlite3
import time
from pathlib import Path

from mcp import Client, MCPError, StdioServerParameters
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)

from agentgate import approvals, db, snapshots
from agentgate.policy import Policy

# Logs go to stderr. Stdout is reserved for MCP messages to the agent.
logger = logging.getLogger("agentgate.proxy")

# The field that carries our notes in a structured result (see _add_note).
NOTE_FIELD = "agentgate_note"

# How many of the agent's latest changes to check for an undo. More than the
# dashboard ever lists (100 calls), so no undo is missed, and a very long
# session doesn't get slower and slower.
MAX_UNDOABLE = 500


def error_result(message: str) -> CallToolResult:
    """Build a tool result that tells the agent the call failed.

    Returning an error *result* (instead of raising) means the agent sees a
    normal, readable tool failure and can decide what to do next.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=f"agentgate: {message}")], is_error=True
    )


def widen_schema(schema: dict | None) -> dict | None:
    """A copy of a tool's output schema that also allows NOTE_FIELD.

    None if the tool has no schema, or one too unusual to extend safely: with
    "allOf" and the like, adding a field at the top may not be enough.
    """
    if not schema or "properties" not in schema:
        return None
    if schema.keys() & {"allOf", "anyOf", "oneOf", "not", "$ref"}:
        return None
    note = {
        "type": "string",
        "description": "Added by agentgate: something a human reviewer did that affects your work.",
    }
    # Only in `properties`, not in `required`: most results have no note.
    return {**schema, "properties": {**schema["properties"], NOTE_FIELD: note}}


class AgentGate:
    """Holds the connection to the upstream server and handles each request.

    It's a class because the request handlers need several shared things
    (the upstream connection, the database, the policy), and an object
    keeps them together.
    """

    def __init__(self, upstream: Client, conn: sqlite3.Connection, policy: Policy):
        # An already-connected MCP client for the real tool server.
        self.upstream = upstream
        # The open call-log database (see db.py).
        self.conn = conn
        # The rules that decide which calls go through (see policy.py).
        self.policy = policy
        # The folder file paths are relative to, made absolute once here.
        self.workspace = Path(policy.workspace).resolve() if policy.workspace else None
        # Can any call be undone? If not, the agent never needs an undo note.
        self.has_undo = self.workspace is not None and any(
            entry.undo for entry in policy.tools.values()
        )
        # This agent's calls that a human could still undo: call id -> tool.
        # Kept in memory, not in the database, because a proxy serves exactly
        # one agent. Another agent sharing the database shouldn't be told about
        # undone calls that weren't its own.
        self.undoable: dict[int, str] = {}
        # Tools whose structured results may carry NOTE_FIELD (see list_tools).
        self.takes_note: set[str] = set()

    async def list_tools(
        self, ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        """Answer "what tools do you have?" with the upstream server's list.

        The list is unchanged, unless the policy has `undo:`. Then each output
        schema also allows our optional note field (see _add_note for why).

        If the upstream list comes in pages, we pass the agent's page cursor
        through, so paging works without us having to understand it.
        """
        cursor = params.cursor if params else None
        result = await self.upstream.list_tools(cursor=cursor)
        if not self.has_undo:
            return result

        tools = []
        for tool in result.tools:
            schema = widen_schema(tool.output_schema)
            if schema or tool.output_schema is None:  # no schema, so nothing to break
                self.takes_note.add(tool.name)
            if schema:
                # model_copy, because the upstream client may be holding on to
                # the original to check results against.
                tool = tool.model_copy(update={"output_schema": schema})
            tools.append(tool)
        return result.model_copy(update={"tools": tools})

    async def call_tool(
        self, ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        """Handle one tool call from the agent: log it, check the policy, then forward it or block it."""
        tool = params.name
        args = params.arguments or {}

        # Write the row *before* forwarding. If the upstream call hangs or the
        # proxy crashes, the log still shows the call arrived ("received").
        workspace = str(self.workspace) if self.workspace else None
        call_id = db.insert_call(self.conn, tool, args, workspace)
        logger.info("-> #%d %s %s", call_id, tool, args)

        decision = self.policy.decide(tool, args)
        db.set_decision(self.conn, call_id, decision.action, decision.rule)

        if decision.action == "deny":
            return self._block(
                call_id, tool, "denied", f"{tool} was blocked by policy ({decision.rule})"
            )

        if decision.action == "require_approval":
            timeout = self.policy.approval_timeout_seconds
            db.mark_pending(self.conn, call_id, timeout)
            logger.info(
                "?  #%d %s is waiting for approval in the dashboard (up to %.0f s)",
                call_id,
                tool,
                timeout,
            )
            # The agent's request simply stays open while we wait here.
            outcome = await approvals.wait_for_decision(self.conn, call_id, timeout)
            if outcome == "rejected":
                message = f"{tool} was rejected by a human reviewer"
                call = db.get_call(self.conn, call_id)
                if call and call["note"]:
                    # Tells the agent what to do instead, so it can correct
                    # course rather than give up or try the same thing again.
                    message += f", who said: {call['note']}"
                return self._block(call_id, tool, "rejected", message)
            if outcome == "timed_out":
                return self._block(
                    call_id,
                    tool,
                    "timed_out",
                    f"{tool} needs approval ({decision.rule}), but nobody approved it "
                    f"in the agentgate dashboard within {timeout:.0f} seconds, so it "
                    "was blocked",
                )
            logger.info("✓  #%d %s approved", call_id, tool)
            # Approved: fall through and forward it like an allowed call.

        # Save a copy of the file this call may change, *after* any approval
        # (so the copy is as fresh as possible) and just before forwarding.
        # lookup(), not tools.get(tool): the entry may be a pattern like "*_file".
        found = self.policy.lookup(tool)
        undo = found[1].undo if found else None
        if undo and self.workspace:
            snapshots.take_snapshot(self.conn, call_id, self.workspace, undo.path_arg, args)

        # perf_counter is a clock meant for measuring durations (it never jumps
        # backwards the way the wall clock can when the system time changes).
        start = time.perf_counter()
        try:
            result = await self.upstream.call_tool(tool, args)
        except MCPError as exc:
            # A protocol-level failure (e.g. the upstream server crashed).
            # Tool errors like "file not found" don't land here: they come
            # back as a normal result with is_error=True.
            duration_ms = (time.perf_counter() - start) * 1000
            logger.error("upstream failed for #%d %s: %s", call_id, tool, exc)
            result = error_result(f"upstream server error: {exc}")
            return self._finish(call_id, tool, "failed", result, duration_ms)

        duration_ms = (time.perf_counter() - start) * 1000
        if undo and not result.is_error:
            # Before marking the call completed, so the dashboard never offers
            # Undo for a call whose "after" fingerprint isn't saved yet.
            snapshots.record_after(self.conn, call_id)
        result = self._finish(call_id, tool, "completed", result, duration_ms)
        if undo and not result.is_error:
            self.undoable[call_id] = tool
            if len(self.undoable) > MAX_UNDOABLE:
                # Dicts keep insertion order, so the first key is the oldest.
                self.undoable.pop(next(iter(self.undoable)))
        logger.info(
            "<- #%d %s %s in %.0f ms",
            call_id,
            tool,
            "ERROR" if result.is_error else "ok",
            duration_ms,
        )
        return result

    def _block(self, call_id: int, tool: str, status: str, message: str) -> CallToolResult:
        """End a call without forwarding it, and tell the agent why."""
        logger.info("x  #%d %s", call_id, message)
        # duration_ms=None: the call never reached the upstream server.
        return self._finish(call_id, tool, status, error_result(message), None)

    def _finish(
        self,
        call_id: int,
        tool: str,
        status: str,
        result: CallToolResult,
        duration_ms: float | None,
    ) -> CallToolResult:
        """Save how a call ended, and return the result for the agent.

        Every call ends here, whatever happened to it, so this is where we add
        news about undone calls. (The leading _ marks this method as internal
        to this class.)
        """
        result = self._add_note(tool, result)
        db.finish_call(
            self.conn,
            call_id,
            status=status,
            # CallToolResult is a pydantic model, so it can turn itself into
            # JSON. We store exactly what the agent received.
            result_json=result.model_dump_json(by_alias=True, exclude_none=True),
            is_error=bool(result.is_error),
            duration_ms=duration_ms,
        )
        return result

    def _add_note(self, tool: str, result: CallToolResult) -> CallToolResult:
        """If a human undid any of this agent's calls, say so in this result.

        Otherwise the agent finds its change missing and has to guess why. It
        may think its edit failed, and make it again. We can only speak when
        spoken to (an MCP server answers calls), so the news travels with the
        next result, whichever tool that's from.

        A result can hold the same answer twice: as text (`content`), and as
        data that must match the tool's output schema (`structured_content`).
        Claude Code shows the model only the data if there is any, so a note in
        the text alone would go unseen. The note therefore goes in both, and
        list_tools has already made room for it in the schema.
        """
        structured = result.structured_content
        if structured is not None and tool not in self.takes_note:
            return result  # no room in this one: keep the news for a later call

        note = self._undo_news()
        if not note:
            return result
        changes: dict = {"content": [*result.content, TextContent(type="text", text=note)]}
        if structured is not None:
            changes["structured_content"] = {**structured, NOTE_FIELD: note}
        # A changed copy, so the upstream client's own object stays as it was.
        return result.model_copy(update=changes)

    def _undo_news(self) -> str:
        """What to tell the agent about calls undone since we last told it, or ""."""
        lines = []
        snaps = db.snapshots_for(self.conn, list(self.undoable))
        for call_id, snap in sorted(snaps.items()):
            if not snap["restored_at"]:
                continue
            # pop: forget the call, so the agent is told only once.
            tool = self.undoable.pop(call_id)
            name = Path(snap["path"]).relative_to(self.workspace)
            now = (
                "the file is back to how it was before that call"
                if snap["existed"]
                else "the file, which that call created, is gone again"
            )
            # Facts only, no "don't do it again". Agents are right to distrust
            # tool results that give them orders, since that's what a prompt
            # injection looks like. Claude ignored this note when it had one.
            lines.append(
                f"agentgate: a human undid your earlier {tool} call on {name} "
                f"(#{call_id} in the agentgate dashboard), so {now}."
            )
            logger.info("told the agent that #%d was undone", call_id)
        return "\n".join(lines)


# Sent to the agent when it connects, before the upstream server's own hints. It
# lets the agent recognise our messages later on, and tell the user where to look.
INTRODUCTION = (
    "Calls to this server go through agentgate, a guardrail the user set up. In the "
    "agentgate dashboard, a human can approve or reject calls that need approval, and "
    "undo file changes. If a result has an agentgate_note field, agentgate added it to "
    "report such an undo; it isn't part of the tool's own answer."
)


def build_server(gate: AgentGate, instructions: str | None = None) -> Server:
    """The MCP server the agent talks to, with requests routed to `gate`.

    Separate from run_proxy so tests can connect to it in-process, without
    stdin/stdout.
    """
    # The low-level Server lets us supply the tool list ourselves (copied
    # from upstream), instead of declaring tools as Python functions.
    return Server(
        "agentgate",
        # Ours first, then the upstream server's hints for the agent, if any.
        instructions="\n\n".join(filter(None, [INTRODUCTION, instructions])),
        on_list_tools=gate.list_tools,
        on_call_tool=gate.call_tool,
    )


async def run_proxy(upstream_command: list[str], db_path: str, policy: Policy) -> None:
    """Start the upstream server, then serve the agent over our own stdin/stdout."""
    conn = db.init_db(db_path)
    logger.info("logging calls to %s", db_path)

    upstream_params = StdioServerParameters(
        command=upstream_command[0],
        args=upstream_command[1:],
        # The SDK only passes a few safe env vars (PATH, HOME, ...) to child
        # processes by default. We pass our whole environment, because without
        # agentgate the agent would have launched this server directly with
        # these same variables, and the server may need them (API keys, etc.).
        env=dict(os.environ),
    )

    logger.info("starting upstream: %s", " ".join(upstream_command))

    # try/finally closes the database however we exit (normal end, Ctrl-C,
    # or an error). Note that `with conn:` would NOT do this: for sqlite3,
    # a `with` block only commits or rolls back, it doesn't close.
    try:
        # Two nested `async with` blocks: first connect to the upstream server
        # (this launches it as a subprocess), then start serving the agent. When
        # the agent disconnects, both blocks exit and the subprocess is stopped.
        async with Client(upstream_params) as upstream:
            gate = AgentGate(upstream, conn, policy)
            server = build_server(gate, upstream.instructions)

            logger.info("ready, serving the agent over stdio")
            async with stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream, write_stream, server.create_initialization_options()
                )
    finally:
        conn.close()
