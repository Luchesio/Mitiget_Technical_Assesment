"""Role → permission mapping, kept in code so every environment gets identical roles.

Groups are created/updated after every ``migrate`` (see ``AuditConfig.ready``).
Department heads and action owners need no group: their rights come from their
*relationship* to the record (head of the audited department, owner of the action).
"""

AUDITOR = "Auditor"
AUDIT_ADMIN = "Audit Admin"

ROLE_PERMISSIONS: dict[str, list[str]] = {
    AUDITOR: ["create_finding", "verify_finding", "reopen_finding"],
    # A module admin has full rights inside the audit module.
    AUDIT_ADMIN: ["create_finding", "verify_finding", "reopen_finding", "administer_findings"],
}


def ensure_roles(sender=None, **kwargs) -> None:
    from django.contrib.auth.models import Group, Permission

    for role, codenames in ROLE_PERMISSIONS.items():
        group, _ = Group.objects.get_or_create(name=role)
        perms = Permission.objects.filter(content_type__app_label="audit", codename__in=codenames)
        group.permissions.set(perms)
