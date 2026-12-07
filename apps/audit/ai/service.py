"""AI assistant orchestration: prompt → provider → validate → (fallback) → log."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from rest_framework import serializers

from apps.audit.ai import prompts
from apps.audit.ai.providers import AIProviderError, get_llm_provider
from apps.audit.models import AIInteraction, Finding, FindingHistory, Severity
from apps.audit.selectors import tenant_today

logger = logging.getLogger(__name__)

DISCLAIMER = "AI-generated and advisory only. Review before acting; no data has been changed."
DUE_DAYS_BY_SEVERITY = {Severity.CRITICAL: 14, Severity.HIGH: 30, Severity.MODERATE: 60, Severity.LOW: 90}


# --------------------------------------------------------------------------- #
# Output schemas – model output is untrusted until it passes these
# --------------------------------------------------------------------------- #
class _ActionSuggestion(serializers.Serializer):
    title = serializers.CharField(max_length=255)
    description = serializers.CharField(max_length=1500)
    suggested_owner_role = serializers.CharField(max_length=120)
    suggested_due_in_days = serializers.IntegerField(min_value=1, max_value=365)


class SuggestionOutput(serializers.Serializer):
    suggested_severity = serializers.ChoiceField(choices=Severity.values)
    severity_rationale = serializers.CharField(max_length=1000)
    root_cause_hypotheses = serializers.ListField(child=serializers.CharField(max_length=500), max_length=5)
    corrective_actions = serializers.ListField(child=_ActionSuggestion(), min_length=1, max_length=5)
    regulatory_considerations = serializers.ListField(
        child=serializers.CharField(max_length=500), max_length=5, required=False, default=list
    )


class SummaryOutput(serializers.Serializer):
    summary = serializers.CharField(max_length=4000)
    key_facts = serializers.ListField(
        child=serializers.CharField(max_length=500), max_length=8, required=False, default=list
    )


# --------------------------------------------------------------------------- #
# Deterministic fallback ("rule-based assistant")
# --------------------------------------------------------------------------- #
_SEVERITY_KEYWORDS = [
    (
        Severity.CRITICAL,
        ("fraud", "breach", "data leak", "sanction", "money laundering", "privileged access", "unauthori"),
    ),
    (
        Severity.HIGH,
        ("bypass", "override", "segregation", "without approval", "second signature", "not performed", "no review"),
    ),
    (Severity.MODERATE, ("incomplete", "delayed", "outdated", "inconsistent", "not documented", "late")),
]

_THEMES = [
    (
        ("approval", "bypass", "override", "signature", "authori"),
        [
            (
                "Enforce approval controls in the system",
                "Configure the application so the transaction cannot be released without the required "
                "approval; remove manual override paths.",
                "Head of IT / Application owner",
            ),
            (
                "Investigate every bypass instance",
                "Review each exception in the period, confirm whether losses occurred and document conclusions.",
                "Head of the audited department",
            ),
            (
                "Introduce exception monitoring",
                "Produce a daily exception report of approvals bypassed or overridden, reviewed and "
                "signed off by a supervisor.",
                "Operations risk",
            ),
        ],
    ),
    (
        ("access", "privileged", "password", "user review", "recertif"),
        [
            (
                "Perform a full access recertification",
                "Line managers recertify all user and privileged accounts; remove or downgrade inappropriate access.",
                "Information security",
            ),
            (
                "Implement periodic access reviews",
                "Schedule quarterly reviews with evidence retained for audit.",
                "Information security",
            ),
        ],
    ),
    (
        ("backup", "restore", "recovery", "continuity"),
        [
            (
                "Run and document restoration tests",
                "Perform restoration tests for critical systems and retain signed evidence of results.",
                "IT infrastructure",
            ),
            (
                "Define a test schedule",
                "Agree a recurring backup restoration test calendar approved by the CIO.",
                "IT infrastructure",
            ),
        ],
    ),
    (
        ("vendor", "third party", "supplier", "due diligence"),
        [
            (
                "Complete missing due diligence files",
                "Collect outstanding documents for all active vendors and record the review outcome.",
                "Procurement",
            ),
            (
                "Add a contract-onboarding checkpoint",
                "Block vendor onboarding in the procurement system until due diligence is approved.",
                "Procurement",
            ),
        ],
    ),
]

_GENERIC_ACTIONS = [
    (
        "Perform root cause analysis",
        "Document why the control failed (design, operation, or people) with supporting evidence.",
        "Head of the audited department",
    ),
    (
        "Remediate the control gap",
        "Redesign or reinforce the control and update the procedure manual accordingly.",
        "Process owner",
    ),
    (
        "Monitor effectiveness",
        "Track the control for three months and report results to the audit committee.",
        "Risk management",
    ),
]


def _rule_based_suggestion(finding: Finding) -> dict:
    text = f"{finding.title} {finding.description}".lower()
    suggested = finding.severity
    rationale = "No strong risk indicators found in the text; keeping the auditor's rating."
    for severity, words in _SEVERITY_KEYWORDS:
        hit = next((w for w in words if w in text), None)
        if hit:
            suggested = severity
            rationale = f"The description mentions '{hit}', which typically indicates {severity} risk."
            break
    if re.search(r"\b(\d{2,})\s+(times|instances|occasions|cases)\b", text):
        rationale += " Repeated occurrences suggest a systemic, not one-off, control failure."

    actions = next((acts for words, acts in _THEMES if any(w in text for w in words)), _GENERIC_ACTIONS)
    due = DUE_DAYS_BY_SEVERITY[Severity(suggested)]
    return {
        "suggested_severity": suggested,
        "severity_rationale": rationale,
        "root_cause_hypotheses": [
            "Control is manual or can be overridden in the system.",
            "Insufficient supervisory review of exceptions.",
        ],
        "corrective_actions": [
            {"title": t, "description": d, "suggested_owner_role": r, "suggested_due_in_days": due}
            for t, d, r in actions
        ],
        "regulatory_considerations": ["Retain evidence of remediation for regulator and external auditor review."],
    }


# --------------------------------------------------------------------------- #
# Timeline (ground truth for summaries)
# --------------------------------------------------------------------------- #
def build_timeline(finding: Finding) -> list[str]:
    """Human readable, tenant-local timeline built straight from the history ledger."""
    tz = ZoneInfo(finding.tenant.timezone)
    lines = []
    for h in FindingHistory.objects.filter(finding=finding).select_related("actor").order_by("sequence"):
        when = h.created_at.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
        who = h.actor.full_name
        if h.event_type == FindingHistory.EventType.CREATED:
            what = "raised the finding as a draft"
        elif h.event_type == FindingHistory.EventType.TRANSITION:
            what = f"moved it from {h.from_state} to {h.to_state} ({h.changes.get('action')})"
        elif h.event_type == FindingHistory.EventType.ACTION_ADDED:
            c = h.changes
            what = f"added corrective action '{c.get('title')}' owned by {c.get('owner')}, due {c.get('due_date')}"
        elif h.event_type == FindingHistory.EventType.ACTION_COMPLETED:
            what = f"completed corrective action '{h.changes.get('title')}'"
        elif h.event_type == FindingHistory.EventType.ACTION_UPDATED:
            fields = ", ".join(k for k in h.changes if k != "action_id")
            what = f"changed a corrective action ({fields})"
        else:
            what = f"updated {', '.join(h.changes)}"
        reason = f' – reason: "{h.reason}"' if h.reason else ""
        lines.append(f"{when} – {who} {what}{reason}")
    return lines


def _rule_based_summary(finding: Finding, timeline: list[str]) -> dict:
    opened = len(timeline)
    return {
        "summary": (
            f"Finding '{finding.title}' ({finding.severity} severity) in {finding.department.name} is currently "
            f"'{finding.state}'. The ledger holds {opened} recorded event(s); the timeline below lists each "
            "change with the responsible person, time and reason."
        ),
        "key_facts": timeline[:5],
    }


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _digest(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _run(*, kind, finding, user, system, prompt, prompt_version, schema, fallback) -> tuple[dict, AIInteraction]:
    provider = get_llm_provider()
    used_fallback, fallback_reason, latency, model_name = False, "", 0, ""
    if provider is None:
        data, used_fallback, fallback_reason = fallback(), True, "No AI provider configured (AI_API_KEY empty)."
    else:
        try:
            response = provider.complete_json(system=system, user=prompt)
            serializer = schema(data=response.data)
            if not serializer.is_valid():
                raise AIProviderError(f"Model output failed validation: {sorted(serializer.errors)}")
            data, latency, model_name = serializer.validated_data, response.latency_ms, response.model
        except AIProviderError as exc:
            logger.warning("ai.fallback kind=%s finding=%s reason=%s", kind, finding.pk, exc)
            data, used_fallback, fallback_reason = fallback(), True, str(exc)[:255]

    interaction = AIInteraction.objects.create(
        tenant_id=finding.tenant_id,
        finding=finding,
        requested_by=user,
        kind=kind,
        provider="rule_based" if used_fallback else provider.name,
        model_name="" if used_fallback else model_name,
        prompt_version=prompt_version,
        input_digest=_digest(system, prompt),
        output=dict(data),
        used_fallback=used_fallback,
        fallback_reason=fallback_reason,
        latency_ms=latency,
    )
    return dict(data), interaction


def _meta(interaction: AIInteraction) -> dict:
    return {
        "interaction_id": interaction.pk,
        "provider": interaction.provider,
        "model": interaction.model_name or None,
        "prompt_version": interaction.prompt_version,
        "used_fallback": interaction.used_fallback,
        "fallback_reason": interaction.fallback_reason or None,
        "disclaimer": DISCLAIMER,
    }


def suggest_remediation(*, finding: Finding, user) -> dict:
    prompt = prompts.SUGGEST_USER_TEMPLATE.format(
        title=finding.title,
        severity=finding.severity,
        department=finding.department.name,
        description=finding.description,
    )
    data, interaction = _run(
        kind=AIInteraction.Kind.SUGGESTION,
        finding=finding,
        user=user,
        system=prompts.SUGGEST_SYSTEM,
        prompt=prompt,
        prompt_version=prompts.SUGGEST_PROMPT_VERSION,
        schema=SuggestionOutput,
        fallback=lambda: _rule_based_suggestion(finding),
    )
    # Dates are computed by us in the tenant's calendar – never trusted from the model.
    today = tenant_today(finding.tenant)
    data["corrective_actions"] = [
        {**dict(a), "suggested_due_date": today + timedelta(days=int(a["suggested_due_in_days"]))}
        for a in data["corrective_actions"]
    ]
    data["severity_differs_from_recorded"] = data["suggested_severity"] != finding.severity
    return {**data, "meta": _meta(interaction)}


def summarize_for_regulator(*, finding: Finding, user) -> dict:
    timeline = build_timeline(finding)
    prompt = prompts.SUMMARY_USER_TEMPLATE.format(
        title=finding.title,
        severity=finding.severity,
        state=finding.state,
        department=finding.department.name,
        timezone=finding.tenant.timezone,
        timeline="\n".join(timeline) or "(no events)",
    )
    data, interaction = _run(
        kind=AIInteraction.Kind.SUMMARY,
        finding=finding,
        user=user,
        system=prompts.SUMMARY_SYSTEM,
        prompt=prompt,
        prompt_version=prompts.SUMMARY_PROMPT_VERSION,
        schema=SummaryOutput,
        fallback=lambda: _rule_based_summary(finding, timeline),
    )
    # The verifiable timeline always travels with the prose.
    return {**data, "timeline": timeline, "meta": _meta(interaction)}
