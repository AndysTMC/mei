"""Guardrail engine (§13.2): pure Chain-of-Responsibility evaluator from action facts to allow, ask, or deny."""

from collections.abc import Sequence
from pathlib import Path

from mei.guardrails.base import (
    POLICY_VERSION,
    PRESETS,
    TREE_ROLES,
    Decision,
    Facts,
    Grant,
    GrantRule,
    PolicyContext,
    PolicyRule,
    Preset,
    Scope,
    Subject,
    covers,
    rules_for,
)
from mei.guardrails.path_rules import PathRules
from mei.guardrails.rules import AutopilotRule, BlocklistRule, PermissionRule, RiskFloorRule


class GuardrailEngine:
    """Evaluates proposed actions top-to-bottom through an ordered sequence of `PolicyRule`s."""

    def __init__(self, rules: Sequence[PolicyRule] | None = None) -> None:
        self._rules: tuple[PolicyRule, ...] = tuple(rules) if rules is not None else (
            BlocklistRule(),
            RiskFloorRule(),
            PermissionRule(),
            AutopilotRule(),
        )

    def evaluate(
        self,
        facts: Facts,
        preset: Preset,
        grants: Sequence[Grant],
        path_rules: PathRules,
        home: Path,
    ) -> Decision:
        ctx = PolicyContext(facts=facts, preset=preset, grants=tuple(grants), rules=path_rules, home=home)
        for rule in self._rules:
            decision = rule.evaluate(ctx)
            if decision is not None:
                return decision
        raise RuntimeError("guardrail rule chain must terminate with a decision")


DEFAULT_ENGINE = GuardrailEngine()


def evaluate(facts: Facts, preset: Preset, grants: list[Grant], rules: PathRules, home: Path) -> Decision:
    """Pure policy evaluation entrypoint delegating to `DEFAULT_ENGINE`."""
    return DEFAULT_ENGINE.evaluate(facts, preset, grants, rules, home)


__all__ = [
    "DEFAULT_ENGINE",
    "POLICY_VERSION",
    "PRESETS",
    "TREE_ROLES",
    "Decision",
    "Facts",
    "Grant",
    "GrantRule",
    "GuardrailEngine",
    "PolicyContext",
    "PolicyRule",
    "Preset",
    "Scope",
    "Subject",
    "covers",
    "evaluate",
    "rules_for",
]
