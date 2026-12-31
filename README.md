# agentgate

[![tests](https://github.com/hartejrandhawa/agentgate/actions/workflows/test.yml/badge.svg)](https://github.com/hartejrandhawa/agentgate/actions/workflows/test.yml)

A guardrail proxy for AI agents: it sits between an agent (like Claude Code) and an MCP tool server, logs every tool call, blocks or holds risky ones according to a YAML policy, lets a human approve them in a web dashboard, and can undo file changes.

```
agent (Claude Code) --stdio--> agentgate --stdio--> real MCP server
                                   |
                     agentgate.db (SQLite) <--> dashboard (http://127.0.0.1:8765)
```

The agent sees the same tools as before. agentgate decides what happens to each call.

It only guards calls that go through it. Claude Code's built-in tools (editing files, running commands) and its other MCP servers don't.

![Dashboard with a $500 payment and a file delete waiting for approval, and a note typed for the agent](docs/approvals.png)

<details>
<summary>After approving the payment and rejecting the delete with a note</summary>

![Call log with the rejected delete opened to show the note the agent received, and undo buttons on file changes](docs/call-log.png)

</details>

## Setup

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/hartejrandhawa/agentgate.git
cd agentgate
uv sync
```

## Quick start with the demo server

The repo includes a demo MCP server with file tools (confined to `demo_workspace/`) and fake `send_email` / `pay_invoice` tools, plus an example policy for it.

```bash
# Terminal 1: the dashboard. Open http://127.0.0.1:8765
uv run agentgate dashboard

# Terminal 2: call every demo tool through agentgate with the example policy
uv run python scripts/try_demo.py --policy policy.example.yaml
```

You'll see `send_email` blocked, and `delete_file` and `pay_invoice 500.00` wait for you in the dashboard. Approve or reject them, then try **Undo** on the file calls.

## Use it with Claude Code

Register agentgate as the MCP server, with the real server's command after `--`:

```bash
claude mcp add agentgate-demo -- \
  uv run --directory /path/to/agentgate \
  agentgate proxy --policy policy.example.yaml \
  -- python -m agentgate.demo_server --workspace demo_workspace
```

`--directory` makes everything run from the repo folder, so the relative paths (`policy.example.yaml`, `demo_workspace`, `agentgate.db`) all point to the same places. Start `uv run agentgate dashboard` in that folder too, then ask Claude to pay a $500 invoice.

To guard a different server, put its command after the last `--` and write a policy for its tools.

## Commands

| Command | What it does |
|---|---|
| `agentgate proxy [--db FILE] [--policy FILE] -- <server command…>` | Runs the proxy in front of an MCP server. Without `--policy`, every call is allowed (and still logged). |
| `agentgate dashboard [--db FILE] [--port N]` | Runs the web dashboard on `127.0.0.1` (default port 8765). |
| `agentgate policy check FILE [--tool NAME] [--args JSON]` | Checks a policy file for mistakes. With `--tool`, shows what the policy would do with that call, and why. Nothing is started or logged. |
| `agentgate --version` | Prints the installed version. |

Both default to `--db agentgate.db`. The proxy and the dashboard must use the **same file**: it's how they talk to each other.

## The dashboard

- **Waiting for you:** each held call counts down to its timeout. If you reject one, you can tell the agent why ("use INV-5 instead"). It gets your note in the error, so it can change course.
- **In the tab:** the title shows how many calls are waiting, like "(2) agentgate", and the icon turns amber.
- **Recent calls:** click a row to see its full arguments and result. To fit more in, the table leaves the workspace folder out of paths, and shows only the changed lines of a diff. The approval card always shows the full arguments.

## The policy file

See [`policy.example.yaml`](policy.example.yaml) for a complete example.

```yaml
default: allow                  # action for tools not listed below (required)
approval_timeout_seconds: 300   # how long a call waits for approval before it's blocked
workspace: demo_workspace       # folder that tool file paths are relative to (needed for undo)

tools:
  send_email:  { action: deny }
  delete_file: { action: require_approval, undo: { type: file, path_arg: path } }
  "*_secret":  { action: deny }   # a pattern: every tool whose name ends in _secret
  pay_invoice:
    action: allow               # used when no rule matches
    rules:                      # checked top to bottom, first match wins
      - when: { arg: amount, op: ">", value: 100 }
        action: require_approval
```

- **Patterns:** a tool name can be a pattern: `*` (any characters), `?` (one character), `[abc]` (one of those characters). Matching is case-sensitive.
- **Which entry applies:** the entry with the tool's exact name; otherwise the **first matching pattern, in file order**; otherwise `default`. So `"*": { action: deny }` above `read_file: { action: allow }` still allows `read_file`.
- **Actions:** `allow`, `deny` (the agent gets an error and the call never reaches the server), `require_approval` (the call waits for the dashboard).
- **Rule operators:** `==` `!=` `>` `>=` `<` `<=` `in` (argument is one of a list) `contains` (text contains a substring, or a list contains an item). `contains` ignores upper/lower case, so `password` also catches `Password`; `==`, `!=` and `in` are exact.
- **Fails closed:** if a rule can't be checked against what the agent sent (`amount: "lots"`, `"NaN"`, `true`), the call is denied. Numeric strings like `"500"` are compared as numbers, because the server would accept them as numbers too.
- **`workspace`:** a relative path is taken from the folder agentgate runs in, which is where the upstream server starts too.
- Mistakes in the file (unknown keys, unknown actions, wrong value types) stop agentgate at startup with an error that points at the problem.

### Checking a policy

`agentgate policy check` loads the file and, with `--tool`, dry-runs one call:

```console
$ uv run agentgate policy check policy.example.yaml --tool pay_invoice --args '{"amount": 500}'
pay_invoice {"amount": 500}
  -> require_approval  (tools.pay_invoice.rules[0] (amount > 100))
  waits up to 300 s for approval in the dashboard
```

If other entries also matched the tool but lost to the first one, it lists them under "also matched, but ignored", so overlapping patterns don't surprise you.

### Timeouts: approval vs. the agent

A call waiting for approval keeps the agent's request open. Keep `approval_timeout_seconds` **shorter** than the agent's own tool timeout, or the agent gives up first and the call is recorded as `cancelled`.

Claude Code waits long enough by default. After 2 minutes it moves the call to the background, carries on, and picks up the result once you decide (checked with version 2.1.358). It only gives up early if you've set the `MCP_TOOL_TIMEOUT` environment variable, which is in milliseconds, to less than your approval timeout.

## Undo

For tools with `undo: { type: file, path_arg: … }`, agentgate saves the file's bytes (or notes that it didn't exist) before the call runs. **Undo** in the dashboard puts it back, or deletes a file the call created.

agentgate then tells the agent, along with the result of its next call: "a human undid your earlier edit_file call on notes.txt…". Without that, the agent finds its change missing and may just make it again. An agent that reads structured results gets the note in an extra optional field, `agentgate_note`, which agentgate adds to each tool's output schema when the policy uses `undo:`.

Undo refuses rather than doing damage:

- if the file has changed since the call (by a later call or by hand). Undo later calls first, newest first.
- if the path now leads outside the workspace (for example, a folder was swapped for a symlink).
- if the call failed, was already undone, or no copy was saved.

What it can't do:

- Tools without `undo:` can't be undone. An email can't be unsent, so the dashboard shows "—" instead of a button.
- Files over 5 MB, folders, and paths outside the workspace aren't copied. The call still runs, and the dashboard shows why it can't be undone.

## Security notes

The dashboard can approve payments and rewrite files, so:

- It listens on `127.0.0.1` only, with no option to change that.
- It only answers requests addressed to `127.0.0.1` or `localhost`. This blocks DNS rebinding.
- Approve, reject and undo require an `X-Agentgate` header, which other websites can't make your browser send. This blocks CSRF.
- Tool arguments come from the agent, so the page shows them only as plain text (`textContent`), never as HTML.
- The policy never runs code from the file: rules use the fixed operators above, and the YAML is read with `yaml.safe_load`.

## Known limits

- If the proxy is killed while a call is waiting, the dashboard keeps offering it until its approval deadline. After that it shows as `expired` and can't be approved.
- `contains` only looks for the text you give it. An agent can still get round it by spelling or encoding a word differently, so use `deny` or `require_approval` on the whole tool when it really matters.
- Undo covers files only, in a single workspace folder.
- The dashboard has no login. Anyone who can use your computer can use it.

## Project structure

```
src/agentgate/
  cli.py            the `agentgate` command
  proxy.py          the MCP proxy: log -> policy -> approval -> snapshot -> forward
  policy.py         policy file models and decide()
  db.py             SQLite call log and snapshots
  approvals.py      waiting for a human decision
  snapshots.py      undo for file changes
  dashboard/        FastAPI app and the single-page UI
  demo_server.py    demo MCP server with fake tools
scripts/try_demo.py calls every demo tool, directly or through agentgate
tests/              pytest suite, including an end-to-end test
NOTES.md            notes on the MCP Python SDK (2.x) and a macOS gotcha
```

## Development

```bash
uv sync
uv run pytest
```

GitHub Actions runs the same tests on every pull request, on Python 3.12 (the oldest supported) and 3.15.

If `import agentgate` fails on macOS with "No module named 'agentgate'", see [NOTES.md](NOTES.md): iCloud Drive can hide the `.pth` file the editable install relies on.

## License

MIT. See [LICENSE](LICENSE).
