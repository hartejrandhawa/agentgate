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


def error_result(message: str) -> CallToolResult:
    """Build a tool result that tells the agent the call failed.

    Returning an error *result* (instead of raising) means the agent sees a
    normal, readable tool failure and can decide what to do next.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=f"agentgate: {message}")], is_error=True
    )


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

    async def list_tools(
        self, ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        """Answer "what tools do you have?" with the upstream server's list, unchanged.

        If the upstream list comes in pages, we pass the agent's page cursor
        through, so paging works without us having to understand it.
        """
        cursor = params.cursor if params else None
        return await self.upstream.list_tools(cursor=cursor)

    async def call_tool(
        self, ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        """Handle one tool call from the agent: log it, check the policy, then forward it or block it."""
        tool = params.name
        args = params.arguments or {}

        # Write the row *before* forwarding. If the upstream call hangs or the
        # proxy crashes, the log still shows the call arrived ("received").
        call_id = db.insert_call(self.conn, tool, args)
        logger.info("-> #%d %s %s", call_id, tool, args)

        decision = self.policy.decide(tool, args)
        db.set_decision(self.conn, call_id, decision.action, decision.rule)

        if decision.action == "deny":
            return self._block(
                call_id, "denied", f"{tool} was blocked by policy ({decision.rule})"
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
                return self._block(call_id, "rejected", message)
            if outcome == "timed_out":
                return self._block(
                    call_id,
                    "timed_out",
                    f"{tool} needed approval ({decision.rule}), but nobody approved "
                    f"it within {timeout:.0f} seconds, so it was blocked",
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
            self._finish(call_id, "failed", result, duration_ms)
            return result

        duration_ms = (time.perf_counter() - start) * 1000
        if undo and not result.is_error:
            # Before marking the call completed, so the dashboard never offers
            # Undo for a call whose "after" fingerprint isn't saved yet.
            snapshots.record_after(self.conn, call_id)
        self._finish(call_id, "completed", result, duration_ms)
        logger.info(
            "<- #%d %s %s in %.0f ms",
            call_id,
            tool,
            "ERROR" if result.is_error else "ok",
            duration_ms,
        )
        return result

    def _block(self, call_id: int, status: str, message: str) -> CallToolResult:
        """End a call without forwarding it, and tell the agent why."""
        logger.info("x  #%d %s", call_id, message)
        result = error_result(message)
        # duration_ms=None: the call never reached the upstream server.
        self._finish(call_id, status, result, None)
        return result

    def _finish(
        self,
        call_id: int,
        status: str,
        result: CallToolResult,
        duration_ms: float | None,
    ) -> None:
        """Save how a call ended. (The leading _ marks it as internal to this class.)"""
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


def build_server(gate: AgentGate, instructions: str | None = None) -> Server:
    """The MCP server the agent talks to, with requests routed to `gate`.

    Separate from run_proxy so tests can connect to it in-process, without
    stdin/stdout.
    """
    # The low-level Server lets us supply the tool list ourselves (copied
    # from upstream), instead of declaring tools as Python functions.
    return Server(
        "agentgate",
        instructions=instructions,  # the upstream server's hints for the agent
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
