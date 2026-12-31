# MCP SDK notes (mcp 2.3.0, checked against the installed source)

The docs left a few things unclear, so these were confirmed by reading
`.venv/lib/python3.15/site-packages/mcp/` directly.

## Server side

- High-level server: `from mcp.server import MCPServer` (this was `FastMCP` in 1.x).
  Importing `mcp.server.fastmcp` raises an error that points to the migration guide.
- `MCPServer.run()` with no arguments serves over **stdio**.
- Low-level server: `from mcp.server import Server`. Handlers are passed to the constructor:
  ```python
  server = Server("agentgate", on_list_tools=list_tools, on_call_tool=call_tool)
  # async def list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult
  # async def call_tool(ctx, params: CallToolRequestParams) -> CallToolResult
  ```
- Running the low-level server over stdio:
  ```python
  from mcp.server.stdio import stdio_server

  async with stdio_server() as (read_stream, write_stream):
      await server.run(read_stream, write_stream, server.create_initialization_options())
  ```
- While `stdio_server()` is active, the SDK points file descriptor 1 (stdout) at stderr,
  so a stray `print()` can't corrupt the protocol. We still send all our logs to stderr
  on purpose rather than relying on that.

## Client side

- `from mcp import Client, StdioServerParameters, MCPError`
- `Client(...)` accepts a URL, a `StdioServerParameters` (launches a subprocess),
  or a **`Server` / `MCPServer` object for in-process connections**. That last option
  makes tests easy: no subprocess needed.
- `StdioServerParameters(command, args=[], env=None, cwd=None, ...)`. The child process
  only inherits an allow-list of env vars (PATH, HOME, ...). Pass anything else with `env=`.
- `await client.call_tool(name, arguments, read_timeout_seconds=None, ...)` returns a `CallToolResult`.
  The default timeout comes from `Client(read_timeout_seconds=...)`, which is `None`.
- `CallToolResult` fields are snake_case: `content`, `structured_content`, `is_error`.
- A result can hold the same answer twice: text in `content`, and data in `structured_content` that must
  match the tool's output schema. **Checked with Claude Code 2.1.358:** if there is structured content, the
  model sees only that, not the text. Fields the schema doesn't allow turn the result into an error. That's
  why agentgate's undo note needs a field of its own in the schema (`widen_schema` in `proxy.py`).
- Notes to the agent should state facts, not give orders. When the undo note ended with "Don't redo it",
  Claude treated it as a possible prompt injection and ignored it. Without that line, and with agentgate
  introducing itself in the server instructions, it told the user what had happened.
- A tool error comes back as `is_error=True` (no exception). `MCPError` is raised only
  for protocol-level (JSON-RPC) errors.
- `Client` has a response cache (`cache=CacheConfig()`). **Checked:** it only caches the four
  list methods (`tools/list`, `prompts/list`, `resources/list`, resource templates), never
  `tools/call` (see `Client._cached_fetch` in `mcp/client/client.py`). So every call reaches the
  policy check.

## Misc

- There is no `mcp.__version__`. Use `importlib.metadata.version("mcp")`.
- Python 3.12 is the oldest version agentgate supports (`sqlite3.connect(autocommit=...)` is new in 3.12).
  CI runs the tests on 3.12 and 3.15.

## Gotcha: "No module named 'agentgate'" on macOS

If `uv run python -c "import agentgate"` fails, check:
```bash
ls -lO .venv/lib/python3.15/site-packages/agentgate.pth   # does it say "hidden"?
```
Python 3.13+ skips `.pth` files that have macOS's `hidden` flag, and the editable install
relies on `agentgate.pth` to put `src/` on the import path.

**Cause:** `~/Documents` is synced by iCloud Drive, and iCloud keeps setting the `hidden`
flag on everything inside dot-folders like `.venv`. Clearing it works only until iCloud
sets it again:
```bash
chflags -R nohidden .venv
```
The lasting fix is to keep the project (or at least `.venv`) somewhere iCloud doesn't sync.
