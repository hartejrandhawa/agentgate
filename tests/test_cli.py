"""Tests for the `agentgate` command line (cli.py).

main() takes the arguments as a list, so these tests call it directly instead
of starting a subprocess. argparse ends the program by raising SystemExit
(for --version, --help and usage errors), which pytest.raises can catch;
capsys collects what was printed.
"""

from importlib.metadata import version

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
