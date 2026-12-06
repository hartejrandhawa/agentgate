"""The `agentgate` command line.

    agentgate proxy [--db FILE] -- <command that starts the real MCP server...>

Everything after `--` is the upstream server's command, for example:
    agentgate proxy -- python -m agentgate.demo_server
"""

import argparse
import asyncio
import logging
import sys

from agentgate.proxy import run_proxy


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="agentgate", description="Guardrail proxy for MCP tool servers"
    )
    # Subcommands, like `git commit` / `git push`. Later milestones add `dashboard`.
    subcommands = parser.add_subparsers(dest="command", required=True)

    proxy_parser = subcommands.add_parser(
        "proxy", help="run the proxy in front of an MCP server"
    )
    proxy_parser.add_argument(
        "--db",
        default="agentgate.db",
        help="SQLite file to log calls to (default: ./agentgate.db)",
    )
    proxy_parser.add_argument(
        "upstream",
        nargs=argparse.REMAINDER,  # take every remaining word, flags included
        help="command that starts the upstream MCP server (put it after --)",
    )

    args = parser.parse_args()

    # Send log lines to stderr, never stdout (stdout carries MCP messages).
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="[agentgate] %(message)s"
    )

    if args.command == "proxy":
        upstream = args.upstream
        # Depending on how it was typed, the list may still start with "--".
        if upstream and upstream[0] == "--":
            upstream = upstream[1:]
        if not upstream:
            parser.error(
                "give the upstream server command after --, e.g. agentgate proxy -- python -m agentgate.demo_server"
            )
        asyncio.run(run_proxy(upstream, db_path=args.db))


# Lets `python -m agentgate.cli ...` work too, not just the `agentgate` command.
if __name__ == "__main__":
    main()
