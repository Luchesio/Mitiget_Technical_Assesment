"""Small, composable authorisation policies ("who may do it").

Each policy answers ``allows(user, finding) -> bool`` and can describe itself, so the
same object drives enforcement, error messages and the ``allowed_actions`` list the
API returns to clients. Policies compose with ``AllOf`` / ``AnyOf`` / ``Not``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from apps.accounts.models import User
    from apps.audit.models import Finding


class Policy:
    def allows(self, user: User, finding: Finding) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def describe(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError


@dataclass(frozen=True)
class HasPermission(Policy):
    """User holds a Django permission, e.g. ``audit.create_finding``."""

    perm: str

    def allows(self, user, finding) -> bool:
        return user.has_perm(self.perm)

    def describe(self) -> str:
        return f"permission '{self.perm}'"


@dataclass(frozen=True)
class IsFindingOwner(Policy):
    """User is the head of the audited department."""

    def allows(self, user, finding) -> bool:
        return finding.department.head_id is not None and finding.department.head_id == user.pk

    def describe(self) -> str:
        return "head of the audited department (finding owner)"


@dataclass(frozen=True)
class IsActionOwner(Policy):
    """Used for corrective actions: the user the action is assigned to."""

    action_owner_id: object

    def allows(self, user, finding) -> bool:
        return user.pk == self.action_owner_id

    def describe(self) -> str:
        return "owner of the corrective action"


@dataclass(frozen=True)
class AllOf(Policy):
    policies: tuple[Policy, ...]

    def allows(self, user, finding) -> bool:
        return all(p.allows(user, finding) for p in self.policies)

    def describe(self) -> str:
        return " AND ".join(p.describe() for p in self.policies)


@dataclass(frozen=True)
class AnyOf(Policy):
    policies: tuple[Policy, ...]

    def allows(self, user, finding) -> bool:
        return any(p.allows(user, finding) for p in self.policies)

    def describe(self) -> str:
        return " OR ".join(p.describe() for p in self.policies)


@dataclass(frozen=True)
class Not(Policy):
    policy: Policy

    def allows(self, user, finding) -> bool:
        return not self.policy.allows(user, finding)

    def describe(self) -> str:
        return f"NOT {self.policy.describe()}"


# Named policies used across the workflow ------------------------------------
IS_AUDITOR = HasPermission("audit.create_finding")
IS_AUDIT_ADMIN = HasPermission("audit.administer_findings")
IS_FINDING_OWNER = IsFindingOwner()
CAN_MANAGE_ACTIONS = AnyOf((IS_FINDING_OWNER, IS_AUDIT_ADMIN))
