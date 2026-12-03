"""Rule 3: conjunctive disclosure consent, high-risk task-grant gates, and standing grant evaluation."""

from mei.guardrails.base import Decision, PolicyContext, PolicyRule, ask_decision, covers, granted_decision


class PermissionRule(PolicyRule):
    """Enforces off-machine/cloud disclosure consent (ADR 0031, SEC-09) and covering grants."""

    name = "permission"

    def evaluate(self, ctx: PolicyContext) -> Decision | None:
        facts, preset = ctx.facts, ctx.preset
        e = facts.effects
        eligible = [g for g in ctx.grants if covers(g, facts)]
        untrusted = any(
            s.provenance == "untrusted" or (facts.tainted and s.provenance == "model")
            for s in facts.subjects
        )
        # Every restriction must pass conjunctively: tool-level off-machine egress and cloud
        # model-content disclosure are checked independently (SEC-09).
        if e.disclosure == "off_machine":
            if untrusted:
                return ask_decision("untrusted_disclosure", preset, floor=True)
            eligible = [g for g in eligible if g.discloses]
            if not eligible:
                return ask_decision("disclosure", preset, scopes=("once", "task"))
        if facts.content_disclosure_provider:
            if untrusted:
                return ask_decision("untrusted_disclosure", preset, floor=True)
            eligible = [g for g in eligible if g.content_provider == facts.content_disclosure_provider]
            if not eligible:
                return ask_decision("disclosure", preset, scopes=("once", "task"))
        grant = eligible[0] if eligible else None
        task_grant = next((g for g in eligible if g.task_id is not None), None)
        if e.mutates == "unknown":
            return granted_decision(task_grant) or ask_decision("unknown_effect", preset, scopes=("once", "task"))
        if e.loses_data:
            return granted_decision(task_grant) or ask_decision("loses_data", preset, scopes=("once", "task"))
        if e.visibility == "others":
            return granted_decision(task_grant) or ask_decision("visible_to_others", preset, scopes=("once", "task"))
        if grant is not None:
            return Decision("allow", "granted", grant_id=grant.id)
        return None
