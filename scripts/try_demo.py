"""Try the demo server by hand: list its tools and call each one.

Run from the repo root:
    uv run python scripts/try_demo.py            # talk to the demo server directly
    uv run python scripts/try_demo.py --proxy    # same calls, but through agentgate
    uv run python scripts/try_demo.py --policy policy.example.yaml   # ...with a policy

It launches the server as a subprocess and talks to it over stdio,
exactly the way Claude Code does.
"""

import argparse
import asyncio
import sys

from mcp import Client, StdioServerParameters


def show(label: str, result) -> None:
    """Print a tool result: its text content, flagged if it was an error."""
    text = " ".join(block.text for block in result.content if block.type == "text")
    status = "ERROR" if result.is_error else "ok"
    print(f"  {label:<38} [{status}] {text}")


async def main(via_proxy: bool, policy: str | None) -> None:
    # sys.executable is the Python running this script (the project's .venv),
    # so the subprocess sees the same installed packages.
    demo_server_args = ["-m", "agentgate.demo_server", "--workspace", "demo_workspace"]
    if via_proxy:
        # Start agentgate, and tell it to start the demo server behind it.
        policy_args = ["--policy", policy] if policy else []
        server = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "agentgate.cli",
                "proxy",
                *policy_args,
                "--",
                sys.executable,
                *demo_server_args,
            ],
        )
    else:
        server = StdioServerParameters(command=sys.executable, args=demo_server_args)

    # `async with` starts the subprocess and does the MCP handshake on entry,
    # and shuts the subprocess down on exit, even if something fails.
    async with Client(server) as client:
        tools = await client.list_tools()
        print("Tools the server offers:")
        for tool in tools.tools:
            print(f"  - {tool.name}: {tool.description}")
            print(f"      input schema: {tool.input_schema['properties']}")

        print("\nCalling them:")
        show(
            "write_file notes.txt",
            await client.call_tool(
                "write_file", {"path": "notes.txt", "content": "hello"}
            ),
        )
        show("list_files", await client.call_tool("list_files", {}))
        show(
            "read_file notes.txt",
            await client.call_tool("read_file", {"path": "notes.txt"}),
        )
        show(
            "delete_file notes.txt",
            await client.call_tool("delete_file", {"path": "notes.txt"}),
        )
        show(
            "send_email",
            await client.call_tool(
                "send_email", {"to": "a@example.com", "subject": "Hi", "body": "Test"}
            ),
        )
        show(
            "pay_invoice 42.50",
            await client.call_tool(
                "pay_invoice", {"invoice_id": "INV-1", "amount": 42.5}
            ),
        )

        show(
            "pay_invoice 500.00",
            await client.call_tool(
                "pay_invoice", {"invoice_id": "INV-4", "amount": 500}
            ),
        )

        print("\nThese should all fail safely:")
        show(
            "read_file ../pyproject.toml (escape)",
            await client.call_tool("read_file", {"path": "../pyproject.toml"}),
        )
        show(
            "read_file missing.txt",
            await client.call_tool("read_file", {"path": "missing.txt"}),
        )
        show(
            "pay_invoice -5",
            await client.call_tool(
                "pay_invoice", {"invoice_id": "INV-2", "amount": -5}
            ),
        )
        show(
            "pay_invoice amount='lots'",
            await client.call_tool(
                "pay_invoice", {"invoice_id": "INV-3", "amount": "lots"}
            ),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--proxy", action="store_true", help="go through the agentgate proxy"
    )
    parser.add_argument(
        "--policy", help="policy file for the proxy (implies --proxy)"
    )
    args = parser.parse_args()
    asyncio.run(main(via_proxy=args.proxy or bool(args.policy), policy=args.policy))
