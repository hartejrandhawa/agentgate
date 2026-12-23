"""Tests for the policy (agentgate/policy.py).

decide() is a pure function, so these tests need no database, server or
async code: build a Policy, ask it about a call, check the answer.
"""

from pathlib import Path

import pytest
import yaml

from agentgate.policy import Policy, PolicyError, load_policy

REPO_ROOT = Path(__file__).parent.parent


def make_policy(**tools) -> Policy:
    """Shortcut: a policy with `default: allow` and the given tools."""
    return Policy.model_validate({"default": "allow", "tools": tools})


def rule(arg, op, value, action="require_approval") -> dict:
    """Shortcut for one rule written as a dict, the way it looks in YAML."""
    return {"when": {"arg": arg, "op": op, "value": value}, "action": action}


# --- defaults and tool-level actions ---------------------------------------


def test_unlisted_tool_gets_the_default():
    policy = Policy.model_validate({"default": "deny"})
    decision = policy.decide("anything", {})
    assert decision.action == "deny"
    assert decision.rule == "default"


def test_listed_tool_gets_its_own_action():
    policy = make_policy(send_email={"action": "deny"})
    decision = policy.decide("send_email", {"to": "a@b.c"})
    assert decision.action == "deny"
    assert decision.rule == "tools.send_email"


def test_tool_action_is_the_fallback_when_no_rule_matches():
    policy = make_policy(
        pay_invoice={"action": "allow", "rules": [rule("amount", ">", 100)]}
    )
    decision = policy.decide("pay_invoice", {"amount": 50})
    assert decision.action == "allow"
    assert decision.rule == "tools.pay_invoice"


# --- rule ordering ----------------------------------------------------------


def test_first_matching_rule_wins():
    policy = make_policy(
        pay_invoice={
            "action": "allow",
            "rules": [
                rule("amount", ">", 1000, action="deny"),
                rule("amount", ">", 100, action="require_approval"),
            ],
        }
    )
    # 5000 matches both rules; the first one listed decides.
    assert policy.decide("pay_invoice", {"amount": 5000}).action == "deny"
    # 500 only matches the second.
    decision = policy.decide("pay_invoice", {"amount": 500})
    assert decision.action == "require_approval"
    assert decision.rule == "tools.pay_invoice.rules[1] (amount > 100)"


def test_rule_order_matters():
    # Same two rules, other way round: the broad rule now shadows the narrow one.
    policy = make_policy(
        pay_invoice={
            "action": "allow",
            "rules": [
                rule("amount", ">", 100, action="require_approval"),
                rule("amount", ">", 1000, action="deny"),
            ],
        }
    )
    assert policy.decide("pay_invoice", {"amount": 5000}).action == "require_approval"


# --- each operator ----------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "value", "actual", "expected"),
    [
        (">", 100, 101, True),
        (">", 100, 100, False),
        (">=", 100, 100, True),
        ("<", 10, 9.5, True),
        ("<=", 10, 10, True),
        ("<=", 10, 11, False),
        ("==", 5, 5.0, True),  # numbers compare as numbers
        ("!=", 5, 6, True),
        ("==", "boss@example.com", "boss@example.com", True),
        ("==", "boss@example.com", "BOSS@example.com", False),  # case matters
        ("!=", "boss@example.com", "other@example.com", True),
        ("in", ["a@x.com", "b@x.com"], "b@x.com", True),
        ("in", ["a@x.com", "b@x.com"], "c@x.com", False),
        ("contains", "password", "my password is hunter2", True),
        ("contains", "password", "nothing to see", False),
        ("contains", "password", "My PASSWORD is hunter2", True),  # case is ignored
        ("contains", "Password", "my password is hunter2", True),
        ("contains", "urgent", ["urgent", "finance"], True),
        ("contains", "urgent", ["Urgent", 7], True),
        ("contains", "urgent", ["not urgent"], False),  # a whole item, not part of one
        ("contains", 7, [7, "x"], True),
    ],
)
def test_operators(op, value, actual, expected):
    policy = make_policy(
        t={"action": "allow", "rules": [rule("x", op, value, action="deny")]}
    )
    matched = policy.decide("t", {"x": actual}).action == "deny"
    assert matched == expected


# --- missing arguments and odd values ---------------------------------------


def test_missing_argument_means_the_rule_does_not_apply():
    policy = make_policy(
        pay_invoice={"action": "allow", "rules": [rule("amount", ">", 100)]}
    )
    assert policy.decide("pay_invoice", {"invoice_id": "INV-1"}).action == "allow"


def test_numeric_string_is_compared_as_a_number():
    # The upstream server would pay "500" as 500, so the rule must catch it.
    policy = make_policy(
        pay_invoice={"action": "allow", "rules": [rule("amount", ">", 100)]}
    )
    assert policy.decide("pay_invoice", {"amount": "500"}).action == "require_approval"
    assert policy.decide("pay_invoice", {"amount": "50"}).action == "allow"


@pytest.mark.parametrize(
    "odd_amount", ["lots", "NaN", "inf", None, True, [500], {"v": 500}]
)
def test_values_that_cannot_be_compared_are_denied(odd_amount):
    # Fail closed: if a rule can't be checked, block the call.
    policy = make_policy(
        pay_invoice={"action": "allow", "rules": [rule("amount", ">", 100)]}
    )
    decision = policy.decide("pay_invoice", {"amount": odd_amount})
    assert decision.action == "deny"
    assert decision.rule.startswith("tools.pay_invoice.rules[0]: amount=")


def test_contains_on_a_number_is_denied():
    policy = make_policy(t={"action": "allow", "rules": [rule("x", "contains", "a")]})
    assert policy.decide("t", {"x": 123}).action == "deny"


def test_a_failed_check_stops_at_that_rule():
    # Rule 0 can't be checked, so we deny there, even though rule 1 would allow.
    policy = make_policy(
        t={
            "action": "deny",
            "rules": [
                rule("n", ">", 1, action="deny"),
                rule("n", "==", "x", action="allow"),
            ],
        }
    )
    assert policy.decide("t", {"n": "x"}).action == "deny"


# --- validating the file's shape --------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {},  # no default
        {"default": "maybe"},  # unknown action
        {"default": "allow", "tools": {"t": {"acton": "deny"}}},  # typo in a key
        {"default": "allow", "tools": {"t": {}}},  # tool without an action
        {
            "default": "allow",
            "tools": {"t": {"action": "allow", "rules": [rule("a", "~=", 1)]}},
        },
        {
            "default": "allow",
            "tools": {"t": {"action": "allow", "rules": [rule("a", ">", "100")]}},
        },
        {
            "default": "allow",
            "tools": {"t": {"action": "allow", "rules": [rule("a", "in", "abc")]}},
        },
        {"default": "allow", "approval_timeout_seconds": 0},
        {
            "default": "allow",
            "tools": {"t": {"action": "allow", "undo": {"type": "database"}}},
        },
    ],
)
def test_bad_policies_are_rejected(bad, tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(bad))
    with pytest.raises(PolicyError):
        load_policy(path)


def test_undo_needs_a_workspace():
    undo_tool = {"action": "allow", "undo": {"type": "file", "path_arg": "path"}}
    with pytest.raises(ValueError, match="need a top-level `workspace:`"):
        Policy.model_validate({"default": "allow", "tools": {"write_file": undo_tool}})

    policy = Policy.model_validate(
        {
            "default": "allow",
            "workspace": "demo_workspace",
            "tools": {"write_file": undo_tool},
        }
    )
    assert policy.workspace == "demo_workspace"


def test_error_message_points_at_the_problem(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("default: allow\ntools:\n  send_email: { action: dney }\n")
    with pytest.raises(PolicyError) as exc_info:
        load_policy(path)
    message = str(exc_info.value)
    assert "tools.send_email.action" in message
    assert "dney" in message


def test_missing_file_is_a_policy_error(tmp_path):
    with pytest.raises(PolicyError, match="can't read"):
        load_policy(tmp_path / "nope.yaml")


@pytest.mark.parametrize("text", ["default: [unclosed", "", "just a string"])
def test_broken_or_empty_yaml_is_a_policy_error(text, tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(text)
    with pytest.raises(PolicyError):
        load_policy(path)


def test_yaml_cannot_create_python_objects(tmp_path):
    # yaml.load would build a Python object from this tag; safe_load refuses.
    path = tmp_path / "policy.yaml"
    path.write_text("default: !!python/object/apply:os.system ['echo hacked']\n")
    with pytest.raises(PolicyError, match="not valid YAML"):
        load_policy(path)


# --- patterns in tool names -------------------------------------------------


def policy_with(tools: dict, **top) -> Policy:
    """Like make_policy, but takes a dict, because keys such as "delete_*"
    can't be written as Python keyword arguments. Keys stay in this order."""
    return Policy.model_validate({"default": "allow", **top, "tools": tools})


def test_pattern_matches_tool_names():
    policy = policy_with({"delete_*": {"action": "deny"}})
    decision = policy.decide("delete_file", {})
    assert decision.action == "deny"
    assert decision.rule == "tools.delete_*"  # says which pattern decided
    assert policy.decide("read_file", {}).action == "allow"  # default


def test_exact_name_beats_a_pattern_even_if_listed_later():
    policy = policy_with(
        {"*": {"action": "deny"}, "read_file": {"action": "allow"}}, default="deny"
    )
    assert policy.decide("read_file", {}).rule == "tools.read_file"
    assert policy.decide("read_file", {}).action == "allow"
    assert policy.decide("write_file", {}).action == "deny"


def test_first_matching_pattern_in_file_order_wins():
    policy = policy_with(
        {"delete_*": {"action": "require_approval"}, "*_file": {"action": "deny"}}
    )
    # Both patterns match delete_file; the first one in the file decides.
    assert policy.decide("delete_file", {}).action == "require_approval"
    assert policy.decide("write_file", {}).action == "deny"


def test_star_on_its_own_catches_every_unlisted_tool():
    policy = policy_with({"*": {"action": "require_approval"}})
    for tool in ["a", "github.create_issue", "fs/write"]:
        assert policy.decide(tool, {}).action == "require_approval"


def test_patterns_are_case_sensitive():
    policy = policy_with({"delete_*": {"action": "deny"}})
    assert policy.decide("Delete_file", {}).action == "allow"


def test_question_mark_and_character_classes():
    policy = policy_with({"[ab]_?": {"action": "deny"}})
    assert policy.decide("a_1", {}).action == "deny"
    assert policy.decide("b_x", {}).action == "deny"
    assert policy.decide("c_1", {}).action == "allow"
    assert policy.decide("a_12", {}).action == "allow"  # ? is exactly one character


def test_pattern_entries_can_have_rules():
    policy = policy_with(
        {"pay_*": {"action": "allow", "rules": [rule("amount", ">", 100)]}}
    )
    decision = policy.decide("pay_invoice", {"amount": 500})
    assert decision.action == "require_approval"
    assert decision.rule.startswith("tools.pay_*.rules[0]")
    assert policy.decide("pay_invoice", {"amount": 5}).rule == "tools.pay_*"


def test_matching_keys_lists_every_match_best_first():
    policy = policy_with(
        {
            "*": {"action": "deny"},
            "delete_*": {"action": "deny"},
            "delete_file": {"action": "require_approval"},
            "read_*": {"action": "allow"},
        }
    )
    assert policy.matching_keys("delete_file") == ["delete_file", "*", "delete_*"]
    found = policy.lookup("delete_file")
    assert found is not None and found[0] == "delete_file"
    assert policy.matching_keys("other") == ["*"]
    assert Policy.model_validate({"default": "allow"}).lookup("other") is None


def test_undo_on_a_pattern_still_needs_a_workspace():
    undo_tool = {"action": "allow", "undo": {"type": "file", "path_arg": "path"}}
    with pytest.raises(ValueError, match="need a top-level `workspace:`"):
        policy_with({"*_file": undo_tool})
    policy = policy_with({"*_file": undo_tool}, workspace="ws")
    found = policy.lookup("write_file")
    assert found is not None and found[1].undo is not None


# --- the example file -------------------------------------------------------


def test_example_policy_loads_and_behaves_as_documented():
    policy = load_policy(REPO_ROOT / "policy.example.yaml")
    assert policy.decide("send_email", {}).action == "deny"
    assert policy.decide("pay_invoice", {"amount": 50}).action == "allow"
    assert policy.decide("pay_invoice", {"amount": 500}).action == "require_approval"
    assert policy.decide("delete_file", {"path": "a.txt"}).action == "require_approval"
    assert policy.decide("read_file", {"path": "a.txt"}).action == "allow"
    assert policy.tools["write_file"].undo is not None
    assert policy.workspace == "demo_workspace"
