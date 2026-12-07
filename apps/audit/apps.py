from django.apps import AppConfig
from django.db.models.signals import post_migrate


class AuditConfig(AppConfig):
    name = "apps.audit"
    label = "audit"  # permissions are therefore named "audit.create_finding", as in the brief
    verbose_name = "Internal audit"

    def ready(self) -> None:
        from apps.audit.roles import ensure_roles

        post_migrate.connect(ensure_roles, sender=self, dispatch_uid="audit.ensure_roles")
