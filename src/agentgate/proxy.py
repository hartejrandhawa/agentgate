"""The agentgate proxy: sits between an agent and a real MCP server.

    agent (e.g. Claude Code) --stdio--> agentgate --stdio--> upstream MCP server

To the agent, agentgate *is* the tool server: it offers the upstream
server's tools under the same names. Every call goes through
AgentGate.call_tool before it reaches the upstream server, which is the
spot where later milestones add logging, policy checks, approvals and
undo snapshots. For now (milestone 2) it only forwards and logs to stderr.
"""

import logging
import os
import time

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

    It's a class because later milestones add more state (the database,
    the policy, ...) and the request handlers need access to all of it.
    """

    def __init__(self, upstream: Client):
        # An already-connected MCP client for the real tool server.
        self.upstream = upstream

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
        """Handle one tool call from the agent: forward it upstream and return the result."""
        tool = params.name
        args = params.arguments or {}
        logger.info("-> %s %s", tool, args)

        # perf_counter is a clock meant for measuring durations (it never jumps
        # backwards the way the wall clock can when the system time changes).
        start = time.perf_counter()
        try:
            result = await self.upstream.call_tool(tool, args)
        except MCPError as exc:
            # A protocol-level failure (e.g. the upstream server crashed).
            # Tool errors like "file not found" don't land here: they come
            # back as a normal result with is_error=True.
            logger.error("upstream failed for %s: %s", tool, exc)
            return error_result(f"upstream server error: {exc}")

        duration_ms = (time.perf_counter() - start) * 1000
        logger.info(
            "<- %s %s in %.0f ms",
            tool,
            "ERROR" if result.is_error else "ok",
            duration_ms,
        )
        return result


async def run_proxy(upstream_command: list[str]) -> None:
    """Start the upstream server, then serve the agent over our own stdin/stdout."""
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

    # Two nested `async with` blocks: first connect to the upstream server
    # (this launches it as a subprocess), then start serving the agent. When
    # the agent disconnects, both blocks exit and the subprocess is stopped.
    async with Client(upstream_params) as upstream:
        gate = AgentGate(upstream)

        # The low-level Server lets us supply the tool list ourselves (copied
        # from upstream), instead of declaring tools as Python functions.
        server = Server(
            "agentgate",
            instructions=upstream.instructions,  # pass along the upstream server's hints for the agent
            on_list_tools=gate.list_tools,
            on_call_tool=gate.call_tool,
        )

        logger.info("ready, serving the agent over stdio")
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream, write_stream, server.create_initialization_options()
            )
