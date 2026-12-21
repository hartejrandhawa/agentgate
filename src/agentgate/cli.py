"""The `agentgate` command line.

    agentgate proxy [--db FILE] [--policy FILE] -- <command that starts the real MCP server...>
    agentgate dashboard [--db FILE] [--port N]

Everything after `--` is the upstream server's command, for example:
    agentgate proxy --policy policy.example.yaml -- python -m agentgate.demo_server

The proxy and the dashboard should be given the same --db file: it's how
they talk to each other.
"""

import argparse
import asyncio
import logging
import sys
from importlib.metadata import version

from agentgate.policy import Policy, PolicyError, load_policy
from agentgate.proxy import run_proxy

logger = logging.getLogger("agentgate.cli")


def main(argv: list[str] | None = None) -> None:
    """Run the command line. `argv` is the arguments without the program name;
    None (the normal case) means "read them from sys.argv". Tests pass a list."""
    parser = argparse.ArgumentParser(
        prog="agentgate", description="Guardrail proxy for MCP tool servers"
    )
    # The version installed by uv, read from the package's metadata, so it
    # can't drift from pyproject.toml. (There is no agentgate.__version__.)
    parser.add_argument(
        "--version", action="version", version=f"agentgate {version('agentgate')}"
    )
    # Subcommands, like `git commit` / `git push`.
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
        "--policy",
        help="YAML policy file (see policy.example.yaml). Without one, every call is allowed.",
    )
    proxy_parser.add_argument(
        "upstream",
        nargs=argparse.REMAINDER,  # take every remaining word, flags included
        help="command that starts the upstream MCP server (put it after --)",
    )

    dashboard_parser = subcommands.add_parser(
        "dashboard", help="run the web dashboard for approving calls"
    )
    dashboard_parser.add_argument(
        "--db",
        default="agentgate.db",
        help="the proxy's SQLite file (default: ./agentgate.db)",
    )
    dashboard_parser.add_argument(
        "--port", type=int, default=8765, help="port to listen on (default: 8765)"
    )

    args = parser.parse_args(argv)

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

        # Load the policy *before* starting anything, so a broken file stops
        # us right away with a clear message ("fail fast"), rather than after
        # the agent has connected and started making calls.
        if args.policy:
            try:
                policy = load_policy(args.policy)
            except PolicyError as exc:
                print(f"agentgate: {exc}", file=sys.stderr)
                sys.exit(2)  # exit code 2 is the usual "bad usage/config"
            logger.info("policy loaded from %s", args.policy)
        else:
            policy = Policy(default="allow")
            logger.warning("no --policy given: every call is allowed (but still logged)")

        asyncio.run(run_proxy(upstream, db_path=args.db, policy=policy))

    elif args.command == "dashboard":
        # Imported here, not at the top, so `agentgate proxy` doesn't spend
        # time loading the web framework it never uses. The agent waits for
        # the proxy to start, so its startup time matters.
        import uvicorn

        from agentgate.dashboard.app import create_app

        # Always 127.0.0.1 (this machine only), with no option to change it:
        # anyone who can reach the dashboard can approve payments.
        print(f"agentgate dashboard: http://127.0.0.1:{args.port}  (db: {args.db})", file=sys.stderr)
        uvicorn.run(create_app(args.db), host="127.0.0.1", port=args.port, log_level="warning")


# Lets `python -m agentgate.cli ...` work too, not just the `agentgate` command.
if __name__ == "__main__":
    main()
