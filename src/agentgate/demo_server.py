"""A demo MCP server with fake "risky" tools, for testing agentgate.

The file tools are real but confined to one folder (the "workspace").
send_email and pay_invoice are fake: they only log what they *would* do.

Run it directly (it speaks MCP over stdin/stdout):
    uv run python -m agentgate.demo_server --workspace demo_workspace
"""

import argparse
import logging
import uuid
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

# logging writes to stderr by default. That matters: in a stdio MCP server,
# stdout carries the protocol messages, so we must never print() to it.
logger = logging.getLogger("agentgate.demo_server")


def resolve_in_workspace(workspace: Path, path: str) -> Path:
    """Turn a user-supplied relative path into a safe absolute path.

    Raises ToolError if the path would land outside the workspace, so
    tricks like "../../etc/passwd" are refused.
    """
    # .resolve() makes the path absolute and collapses ".." and symlinks,
    # so we can compare where it *really* points.
    full_path = (workspace / path).resolve()
    if not full_path.is_relative_to(workspace):
        raise ToolError(f"Path {path!r} is outside the workspace")
    return full_path


def create_server(workspace: Path) -> MCPServer:
    """Build the demo server. Every tool below works inside `workspace`."""
    workspace = workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)

    server = MCPServer("agentgate-demo")

    # Each @server.tool() turns a normal function into an MCP tool.
    # The SDK reads the function name, type hints and docstring to build the
    # tool's name, input schema and description that the agent sees.
    #
    # The `annotations` are *hints* a server gives about its tools
    # (read-only? destructive?). A client shouldn't trust them blindly,
    # which is exactly why agentgate has its own policy file.

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_files() -> list[str]:
        """List all files in the workspace."""
        return sorted(
            str(p.relative_to(workspace)) for p in workspace.rglob("*") if p.is_file()
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def read_file(path: str) -> str:
        """Read a text file from the workspace."""
        full_path = resolve_in_workspace(workspace, path)
        if not full_path.is_file():
            raise ToolError(f"File not found: {path}")
        return full_path.read_text()

    @server.tool(annotations=ToolAnnotations(destructive_hint=True))
    def write_file(path: str, content: str) -> str:
        """Create or overwrite a text file in the workspace."""
        full_path = resolve_in_workspace(workspace, path)
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(content)
        logger.info("wrote %d characters to %s", len(content), path)
        return f"Wrote {len(content)} characters to {path}"

    @server.tool(annotations=ToolAnnotations(destructive_hint=True))
    def delete_file(path: str) -> str:
        """Delete a file from the workspace."""
        full_path = resolve_in_workspace(workspace, path)
        if not full_path.is_file():
            raise ToolError(f"File not found: {path}")
        full_path.unlink()
        logger.info("deleted %s", path)
        return f"Deleted {path}"

    @server.tool(annotations=ToolAnnotations(open_world_hint=True))
    def send_email(to: str, subject: str, body: str) -> str:
        """Send an email (fake: nothing is actually sent)."""
        message_id = f"msg_{uuid.uuid4().hex[:8]}"
        logger.info("FAKE email %s to %s: %r", message_id, to, subject)
        return f"Email sent to {to} (message id {message_id})"

    @server.tool(
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=True)
    )
    def pay_invoice(invoice_id: str, amount: float) -> str:
        """Pay an invoice (fake: no money moves)."""
        # Real money code would use decimal.Decimal, because floats can't
        # represent amounts like 0.1 exactly. A float is fine for a fake.
        if amount <= 0:
            raise ToolError("Amount must be positive")
        payment_id = f"pay_{uuid.uuid4().hex[:8]}"
        logger.info(
            "FAKE payment %s: %.2f for invoice %s", payment_id, amount, invoice_id
        )
        return f"Paid {amount:.2f} for invoice {invoice_id} (payment id {payment_id})"

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="agentgate demo MCP server (stdio)")
    parser.add_argument(
        "--workspace",
        default="demo_workspace",
        help="folder the file tools are allowed to touch (default: ./demo_workspace)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="[demo_server] %(message)s")
    server = create_server(Path(args.workspace))
    logger.info("serving over stdio, workspace=%s", Path(args.workspace).resolve())
    server.run()  # no arguments = stdio transport


# This block runs only when the file is executed directly
# (python -m agentgate.demo_server), not when it is imported.
if __name__ == "__main__":
    main()
