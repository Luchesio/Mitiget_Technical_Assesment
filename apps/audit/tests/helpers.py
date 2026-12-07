"""Small helpers shared by tests."""

from apps.audit import services
from apps.audit.models import Finding


def go(finding: Finding, actor, action: str, reason: str = "") -> Finding:
    """Perform a transition with the finding's current version (the happy path)."""
    finding.refresh_from_db()
    return services.transition_finding(
        finding_id=finding.pk, actor=actor, action=action, expected_version=finding.version, reason=reason
    )
