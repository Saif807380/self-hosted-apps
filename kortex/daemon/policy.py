"""Which tier a command runs at (PRD FR-7.2), from the rules in policy.toml.

Pure: commands the user always-allowed live in Postgres, and run_command checks
them only for commands this policy would ask about (tier "ask").
"""

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, fields
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

from .config import KORTEX_DIR

POLICY_PATH = KORTEX_DIR / "policy.toml"
REST = "**"

# never       refused
# always_ask  asks every time; can't become an always-allowed rule
# read_only   runs silently
# safe        runs with a notification
# ask         asks; "Always allow" is offered
Tier = Literal["never", "always_ask", "read_only", "safe", "ask"]
Pattern = tuple[str, ...]


@dataclass(frozen=True)
class Policy:
    never: tuple[Pattern, ...] = ()
    always_ask: tuple[Pattern, ...] = ()
    read_only: tuple[Pattern, ...] = ()
    safe: tuple[Pattern, ...] = ()

    @classmethod
    def load(cls, path: Path = POLICY_PATH) -> "Policy":
        data = tomllib.loads(path.read_text())
        tiers = {f.name for f in fields(cls)}
        if unknown := set(data) - tiers:
            raise ValueError(f"{path}: unknown tiers {sorted(unknown)}")
        return cls(**{tier: tuple(tuple(rule) for rule in data.get(tier, ())) for tier in tiers})


def decide(policy: Policy, argv: Sequence[str]) -> Tier:
    """The first tier with a matching rule, in order of precedence."""
    for tier in ("never", "always_ask", "read_only", "safe"):
        if any(matches(rule, argv) for rule in getattr(policy, tier)):
            return tier
    return "ask"


def matches(rule: Pattern, argv: Sequence[str]) -> bool:
    if rule and rule[-1] == REST:
        head = rule[:-1]
        return len(argv) >= len(head) and all(map(fnmatchcase, argv[: len(head)], head))
    return len(argv) == len(rule) and all(map(fnmatchcase, argv, rule))
