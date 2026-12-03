"""Guardrails domain models and `PolicyRule` ABC for the policy evaluation pipeline."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import msgspec

from mei.domain.types import Effects
from mei.guardrails.path_rules import PathRules, inside
from mei.guardrails.provenance import Provenance

POLICY_VERSION = "1"
Scope = Literal["once", "task", "always"]
TREE_ROLES = frozenset({"folder", "workspace", "cwd"})


@dataclass(frozen=True)
class Preset:
    """User-configurable approval posture; never overrides hard floor rules."""

    name: Literal["cautious", "balanced", "hands_off"]
    allow_user_anchored: bool
    allow_model_in_home: bool
    default_scope: Scope


PRESETS: dict[str, Preset] = {p.name: p for p in (
    Preset("cautious", allow_user_anchored=False, allow_model_in_home=False, default_scope="once"),
    Preset("balanced", allow_user_anchored=True, allow_model_in_home=False, default_scope="once"),
    Preset("hands_off", allow_user_anchored=True, allow_model_in_home=True, default_scope="task"),
)}


class Subject(msgspec.Struct, frozen=True, kw_only=True):
    """A resource touched by a proposed action as the guardrail engine sees it."""

    kind: Literal["path", "app", "setting", "memory", "screen"]
    value: str
    access: Literal["read", "write"]
    role: str = ""
    provenance: Provenance = "model"
    named: bool = False
    label: str = ""


class GrantRule(msgspec.Struct, frozen=True, kw_only=True):
    """One resource scope covered by an approval grant."""

    kind: Literal["path", "app", "setting", "memory", "screen"]
    access: Literal["read", "write"]
    value: str
    tree: bool = False


@dataclass(frozen=True)
class Grant:
    """An active task-scoped or standing approval grant."""

    id: str
    capability: str
    rules: tuple[GrantRule, ...]
    task_id: str | None
    discloses: bool = False
    content_provider: str = ""


@dataclass(frozen=True)
class Facts:
    """Complete factual input describing a proposed action for guardrail evaluation."""

    capability: str
    meta: bool
    effects: Effects
    subjects: tuple[Subject, ...]
    tainted: bool
    always_ask: bool = False
    screen_ok: bool = False
    content_disclosure_provider: str = ""


@dataclass(frozen=True)
class Decision:
    """Result of evaluating a proposed action through the ordered guardrail chain."""

    decision: Literal["allow", "ask", "deny"]
    reason: str
    grant_id: str | None = None
    scopes: tuple[Scope, ...] = ()
    default_scope: Scope = "once"
    version: str = POLICY_VERSION


@dataclass(frozen=True)
class PolicyContext:
    """Immutable evaluation context passed sequentially to each `PolicyRule`."""

    facts: Facts
    preset: Preset
    grants: tuple[Grant, ...]
    rules: PathRules
    home: Path

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(Path(s.value) for s in self.facts.subjects if s.kind == "path")

    @property
    def has_screen(self) -> bool:
        return any(s.kind == "screen" for s in self.facts.subjects)


class PolicyRule(ABC):
    """One ordered link in the guardrail Chain of Responsibility.

    Returning a `Decision` terminates evaluation; returning `None` passes to the next rule.
    """

    name: str

    @abstractmethod
    def evaluate(self, ctx: PolicyContext) -> Decision | None:
        """Return a terminal `Decision`, or `None` to defer to the next rule in the chain."""


def covers(grant: Grant, facts: Facts) -> bool:
    """True when `grant` matches `facts.capability` and covers every subject in `facts`."""
    if grant.capability != facts.capability or not facts.subjects:
        return False
    return all(any(_matches(rule, s) for rule in grant.rules) for s in facts.subjects)


def rules_for(subjects: tuple[Subject, ...]) -> tuple[GrantRule, ...]:
    """Derive grant rules for `subjects` (folder-scoped for files, tree-scoped for command folders)."""
    return tuple(dict.fromkeys(_rule(s) for s in subjects))


def _rule(s: Subject) -> GrantRule:
    if s.kind != "path":
        return GrantRule(kind=s.kind, access=s.access, value=s.value)
    if s.role in TREE_ROLES:
        return GrantRule(kind="path", access=s.access, value=s.value, tree=True)
    return GrantRule(kind="path", access=s.access, value=str(Path(s.value).parent))


def _matches(rule: GrantRule, s: Subject) -> bool:
    if rule.kind != s.kind or rule.access != s.access:
        return False
    if s.kind == "path" and rule.tree:
        return inside(Path(s.value), Path(rule.value))
    if s.kind == "path":
        return Path(s.value).parent == Path(rule.value)
    return rule.value == s.value


def granted_decision(grant: Grant | None) -> Decision | None:
    """Build an allow-via-grant decision when a covering grant exists."""
    return Decision("allow", "granted", grant_id=grant.id) if grant is not None else None


def ask_decision(
    reason: str,
    preset: Preset,
    *,
    floor: bool = False,
    scopes: tuple[Scope, ...] = ("once", "task"),
) -> Decision:
    """Build an ask decision; floor cases restrict offered scopes to `('once',)`."""
    offered: tuple[Scope, ...] = ("once",) if floor else scopes
    default: Scope = preset.default_scope if preset.default_scope in offered else "once"
    return Decision("ask", reason, scopes=offered, default_scope=default)
