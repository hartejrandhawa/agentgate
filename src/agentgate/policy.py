"""The policy: a YAML file that says which tool calls are allowed.

Example (see policy.example.yaml for a full one):

    default: allow                  # tools not listed below
    tools:
      send_email:  { action: deny }
      pay_invoice:
        action: allow               # used when no rule matches
        rules:                      # checked in order, first match wins
          - when: { arg: amount, op: ">", value: 100 }
            action: require_approval
      "delete_*":   { action: require_approval }   # a pattern: any tool named delete_...

Which `tools:` entry applies to a call:
  1. the entry whose key is exactly the tool name, if there is one;
  2. otherwise the first *pattern* key that matches, in file order (the same
     "first match wins" idea as `rules:`). A pattern is a key with * (any
     characters, dots and slashes included), ? (one character) or [abc]
     (one of those characters);
  3. otherwise `default`.

Two parts:
  * pydantic models that check the file's shape when it's loaded, so a typo
    stops agentgate at startup with a clear message, instead of quietly
    letting calls through later;
  * Policy.decide(tool, args): a pure function (no database, no network,
    no clock) that returns a Decision. That makes it easy to test.

Rules use a tiny fixed set of operators. We never eval() anything from the
file: whoever can edit the YAML would then be able to run any Python code.
"""

import math
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

# `Literal` limits a field to exactly these strings. Anything else
# (e.g. "alow") is rejected when the file is loaded.
Action = Literal["allow", "deny", "require_approval"]
Op = Literal["==", "!=", ">", ">=", "<", "<=", "in", "contains"]

# Operators that only make sense for numbers.
NUMERIC_OPS = {">", ">=", "<", "<="}

# Characters that make a `tools:` key a pattern rather than a tool name.
WILDCARDS = set("*?[")


class StrictModel(BaseModel):
    """Base for all our models: unknown keys are an error, not ignored.

    Without this, a typo like `acton: deny` would simply be dropped, and the
    tool would fall back to some other action without any warning.
    """

    model_config = ConfigDict(extra="forbid")


class Condition(StrictModel):
    """One test on one argument, e.g. `amount > 100`."""

    arg: str
    op: Op
    value: Any

    # A model_validator runs after the fields themselves are checked, and can
    # check how they fit together.
    @model_validator(mode="after")
    def check_value_fits_op(self) -> "Condition":
        if self.op in NUMERIC_OPS and not is_number(self.value):
            raise ValueError(
                f"op {self.op!r} needs a number as value, got {self.value!r}"
            )
        if self.op == "in" and not isinstance(self.value, list):
            raise ValueError(f"op 'in' needs a list as value, got {self.value!r}")
        return self


class Rule(StrictModel):
    when: Condition
    action: Action


class UndoConfig(StrictModel):
    """How to snapshot state before a call so it can be undone (see snapshots.py)."""

    type: Literal["file"]
    path_arg: str  # which argument holds the file path, relative to `workspace`


class ToolPolicy(StrictModel):
    action: Action  # used when no rule matches
    rules: list[Rule] = []
    undo: UndoConfig | None = None


class Policy(StrictModel):
    # `default` has no default value on purpose: for a safety setting, the
    # file should say what it wants rather than rely on a hidden choice.
    default: Action
    # Five minutes: in real use, two was easy to miss even with the dashboard open.
    # Field(gt=0): must be greater than zero.
    approval_timeout_seconds: float = Field(default=300, gt=0)
    # The folder that file paths in tool arguments are relative to: the
    # upstream server's workspace. Needed for `undo`. A relative path here is
    # taken from the folder agentgate runs in, which is also where the
    # upstream server starts, so `demo_workspace` means the same folder to both.
    workspace: str | None = None
    # Keys are tool names or patterns. A dict keeps keys in the order they
    # were added, and yaml.safe_load and pydantic both add them in file
    # order, so "first matching pattern in the file" is well defined.
    tools: dict[str, ToolPolicy] = {}

    @model_validator(mode="after")
    def check_undo_has_workspace(self) -> "Policy":
        uses_undo = [name for name, tool in self.tools.items() if tool.undo]
        if uses_undo and self.workspace is None:
            raise ValueError(
                f"tools with undo ({', '.join(uses_undo)}) need a top-level "
                "`workspace:` saying which folder their paths are in"
            )
        return self

    def matching_keys(self, tool: str) -> list[str]:
        """Every `tools:` key that matches this tool, best first: the exact
        name (if listed), then matching patterns in file order.

        Only the first one is used. The rest are for `agentgate policy check`,
        to point out entries that a reader might think apply, but don't.
        """
        keys = [tool] if tool in self.tools else []
        for key in self.tools:
            # fnmatchcase, not fnmatch: fnmatch follows the operating system's
            # rules for file names, which ignore case on Windows. Tool names
            # are case-sensitive everywhere, so "Delete_x" must not match "delete_*".
            if key != tool and is_pattern(key) and fnmatchcase(tool, key):
                keys.append(key)
        return keys

    def lookup(self, tool: str) -> tuple[str, "ToolPolicy"] | None:
        """The `tools:` entry that applies to this tool, with its key, or None
        if none does (then `default` applies)."""
        keys = self.matching_keys(tool)
        if not keys:
            return None
        return keys[0], self.tools[keys[0]]

    def decide(self, tool: str, args: dict[str, Any]) -> "Decision":
        """Decide what to do with one call. Returns the action and why."""
        found = self.lookup(tool)
        if found is None:
            return Decision(self.default, "default")
        # `key` is the tool name, or the pattern that matched it, e.g. "delete_*".
        key, tool_policy = found

        # enumerate() gives each rule's position too, for the explanation.
        for index, rule in enumerate(tool_policy.rules):
            where = f"tools.{key}.rules[{index}]"
            cond = rule.when
            try:
                matched = condition_matches(cond, args)
            except CannotEvaluate as exc:
                # Fail closed: if we can't tell whether a rule applies, block
                # the call. Guessing "no match" could let the agent get round
                # a rule just by sending an odd value (see CannotEvaluate).
                return Decision("deny", f"{where}: {exc}")
            if matched:
                return Decision(
                    rule.action, f"{where} ({cond.arg} {cond.op} {cond.value!r})"
                )

        return Decision(tool_policy.action, f"tools.{key}")


# frozen=True makes a Decision read-only once created, like a tuple.
@dataclass(frozen=True)
class Decision:
    action: Action
    rule: str  # human-readable: which part of the policy decided


class CannotEvaluate(Exception):
    """A rule's test can't be run on the value the agent sent.

    Example: `amount > 100` with amount="lots". It matters for safety:
    the upstream server may still accept odd values (pydantic turns the
    string "500" into the number 500), so we must not just skip the rule.
    """


class PolicyError(Exception):
    """The policy file is missing, isn't valid YAML, or has the wrong shape."""


def is_pattern(key: str) -> bool:
    """True if a `tools:` key is a pattern like "delete_*", not a tool name."""
    return any(char in WILDCARDS for char in key)


def is_number(value: Any) -> bool:
    # bool is a subclass of int in Python (True == 1), so exclude it explicitly.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def as_number(value: Any, arg: str) -> float:
    """Read an argument as a number, accepting numeric strings like "500".

    We accept "500" because the upstream server would too, so treating it as
    "not a number, rule doesn't apply" would be a way round the rule.
    """
    if is_number(value):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            raise CannotEvaluate(f"{arg}={value!r} is not a number") from None
    else:
        raise CannotEvaluate(f"{arg}={value!r} is not a number")

    # NaN ("not a number") makes every comparison False: nan > 100 and
    # nan <= 100 are both False. So "NaN" would slip past `amount > 100`.
    if not math.isfinite(number):
        raise CannotEvaluate(f"{arg}={value!r} is not a finite number")
    return number


def fold_case(value: Any) -> Any:
    """Text with upper/lower case differences removed; anything else unchanged.

    casefold() is lower() made for comparing: it also handles letters that
    lower() leaves different, such as the German "ß" and "SS".
    """
    return value.casefold() if isinstance(value, str) else value


def condition_matches(cond: Condition, args: dict[str, Any]) -> bool:
    """True if the call's arguments meet the condition."""
    if cond.arg not in args:
        # No such argument, so the rule doesn't apply. (If the tool needs the
        # argument, the upstream server will reject the call anyway.)
        return False
    actual = args[cond.arg]

    # When the policy compares with a number, compare as numbers, so that
    # 500, 500.0 and "500" all behave the same.
    if is_number(cond.value) and cond.op in NUMERIC_OPS | {"==", "!="}:
        number = as_number(actual, cond.arg)
        match cond.op:
            case ">":
                return number > cond.value
            case ">=":
                return number >= cond.value
            case "<":
                return number < cond.value
            case "<=":
                return number <= cond.value
            case "==":
                return number == cond.value
            case "!=":
                return number != cond.value

    match cond.op:
        case "==":
            return actual == cond.value
        case "!=":
            return actual != cond.value
        case "in":
            # e.g. { arg: to, op: in, value: [boss@example.com, me@example.com] }
            return actual in cond.value
        case "contains":
            # Substring for text ("body contains 'password'"), item for lists.
            # Upper and lower case count as the same here, or writing "Password"
            # would be a way round a rule about "password". (== and in stay
            # exact: they're for naming one specific value, not for searching.)
            if not isinstance(actual, (str, list)):
                raise CannotEvaluate(f"{cond.arg}={actual!r} is not text or a list")
            if isinstance(actual, str) and not isinstance(cond.value, str):
                raise CannotEvaluate(f"can't look for {cond.value!r} inside text")
            if isinstance(actual, str):
                return fold_case(cond.value) in fold_case(actual)
            return fold_case(cond.value) in [fold_case(item) for item in actual]

    # Only reached if a new op is added to `Op` without handling it above.
    raise CannotEvaluate(f"unknown op {cond.op!r}")


def load_policy(path: str | Path) -> Policy:
    """Read and check a policy file. Raises PolicyError with a readable message."""
    try:
        text = Path(path).read_text()
    except OSError as exc:
        raise PolicyError(f"can't read policy file {path}: {exc.strerror}") from None

    try:
        # safe_load only builds plain data (dicts, lists, strings, numbers).
        # yaml.load can build arbitrary Python objects, which is a security hole.
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"{path} is not valid YAML:\n{exc}") from None

    if not isinstance(data, dict):
        raise PolicyError(
            f"{path} must be a YAML mapping with at least a `default:` key"
        )

    try:
        return Policy.model_validate(data)
    except ValidationError as exc:
        # pydantic's message lists every problem with its location,
        # e.g. "tools.send_email.action: Input should be 'allow', 'deny' ...".
        raise PolicyError(f"{path} has problems:\n{exc}") from None
