"""Tests for the `agentgate` command line (cli.py).

main() takes the arguments as a list, so these tests call it directly instead
of starting a subprocess. argparse ends the program by raising SystemExit
(for --version, --help and usage errors), which pytest.raises can catch;
capsys collects what was printed.
"""

from importlib.metadata import version
from pathlib import Path

import pytest

from agentgate.cli import main


def test_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"agentgate {version('agentgate')}"


def test_proxy_needs_an_upstream_command(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["proxy"])
    assert exit_info.value.code == 2  # argparse's code for a usage error
    assert "give the upstream server command after --" in capsys.readouterr().err


def test_broken_policy_stops_the_proxy_before_it_starts(tmp_path, capsys):
    policy = tmp_path / "policy.yaml"
    policy.write_text("default: alow\n")  # typo: not a valid action

    with pytest.raises(SystemExit) as exit_info:
        # If the policy check didn't stop it, this would try to start a
        # server called "never-started" and fail differently.
        main(["proxy", "--policy", str(policy), "--", "never-started"])

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "has problems" in err
    assert "default" in err


# --- agentgate policy check -------------------------------------------------

EXAMPLE = str(Path(__file__).parent.parent / "policy.example.yaml")


def check(*argv: str) -> int:
    """Run `agentgate policy check ...` and return its exit code."""
    with pytest.raises(SystemExit) as exit_info:
        main(["policy", "check", *argv])
    return exit_info.value.code  # type: ignore[return-value]


def test_check_reports_a_valid_file(capsys):
    assert check(EXAMPLE) == 0
    out = capsys.readouterr().out
    assert "is valid: default allow, 6 tool entries (0 patterns)" in out
    assert "approval timeout 120 s" in out


def test_check_rejects_a_broken_file(tmp_path, capsys):
    policy = tmp_path / "policy.yaml"
    policy.write_text("default: allow\ntools:\n  send_email: { action: dney }\n")
    assert check(str(policy)) == 2
    assert "tools.send_email.action" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv, message",
    [
        (["--tool", "x", "--args", "{not json"], "not valid JSON"),
        (["--tool", "x", "--args", "[1, 2]"], "must be a JSON object"),
        (["--args", "{}"], "--args needs --tool"),
    ],
)
def test_check_rejects_bad_options(argv, message, capsys):
    assert check(EXAMPLE, *argv) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "tool, args, expected",
    [
        ("pay_invoice", '{"amount": 500}', "-> require_approval  (tools.pay_invoice.rules[0]"),
        ("pay_invoice", '{"amount": 5}', "-> allow  (tools.pay_invoice)"),
        ("send_email", "{}", "-> deny  (tools.send_email)"),
        ("anything_else", "{}", "-> allow  (default)"),
    ],
)
def test_check_dry_runs_a_call(tool, args, expected, capsys):
    assert check(EXAMPLE, "--tool", tool, "--args", args) == 0
    assert expected in capsys.readouterr().out


def test_check_mentions_approval_wait_and_undo(capsys):
    check(EXAMPLE, "--tool", "delete_file", "--args", '{"path": "a.txt"}')
    out = capsys.readouterr().out
    assert "waits up to 120 s for approval" in out
    assert "saves an undo copy of the file named in its 'path' argument" in out


def test_check_points_out_patterns_that_lost(tmp_path, capsys):
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "default: deny\n"
        "tools:\n"
        '  "*": { action: deny }\n'
        "  read_file: { action: allow }\n"
        '  "read_*": { action: require_approval }\n'
    )
    assert check(str(policy), "--tool", "read_file") == 0
    out = capsys.readouterr().out
    assert "-> allow  (tools.read_file)" in out
    assert "also matched, but ignored: *, read_*" in out

    assert check(str(policy), "--tool", "write_file") == 0
    out = capsys.readouterr().out
    assert "-> deny  (tools.*)" in out
    assert "also matched" not in out
