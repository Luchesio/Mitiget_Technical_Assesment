"""Create a realistic demo dataset: Apex Holdings (Lagos) and Beta Bank (London).

Findings are driven through the real service layer, so every one of them has a genuine,
hash-chained history – exactly what the API would have produced.

    python manage.py seed_demo           # first run
    python manage.py seed_demo --reset   # wipe the database and seed again
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.accounts.models import User
from apps.audit import services
from apps.audit.models import Severity
from apps.audit.roles import AUDIT_ADMIN, AUDITOR, ensure_roles
from apps.audit.selectors import tenant_today
from apps.tenancy.models import OrgNode, Tenant

PASSWORD = "Passw0rd!"
N = OrgNode.NodeType


class Command(BaseCommand):
    help = "Seed demo tenants, hierarchy, users and findings in every workflow state."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Flush the database first (DESTROYS ALL DATA).")

    def handle(self, *args, reset: bool = False, **options):
        if reset:
            call_command("flush", interactive=False, verbosity=0)
            ensure_roles()
        if Tenant.objects.filter(slug="apex").exists():
            self.stdout.write(self.style.WARNING("Demo data already present. Use --reset to recreate it."))
            return
        logging.getLogger("apps.audit.services").setLevel(logging.WARNING)  # keep the output readable
        with transaction.atomic():
            self._seed()
        self._print_credentials()

    # ------------------------------------------------------------------ helpers
    def _user(self, tenant, username, first, last, title, role=None):
        user = User.objects.create_user(
            username=username,
            password=PASSWORD,
            first_name=first,
            last_name=last,
            email=f"{username}@example.com",
            tenant=tenant,
            job_title=title,
        )
        if role:
            user.groups.add(Group.objects.get(name=role))
        return user

    def _node(self, tenant, name, node_type, parent=None, head=None):
        return OrgNode.objects.create(tenant=tenant, name=name, node_type=node_type, parent=parent, head=head)

    @staticmethod
    def _go(finding, actor, action, reason=""):
        finding.refresh_from_db()
        return services.transition_finding(
            finding_id=finding.pk, actor=actor, action=action, expected_version=finding.version, reason=reason
        )

    # ------------------------------------------------------------------ data
    def _seed(self):
        User.objects.create_superuser("admin", "admin@example.com", "Admin@12345")

        # ---------------- Apex Holdings (Lagos, UTC+1)
        apex = Tenant.objects.create(name="Apex Holdings", slug="apex", timezone="Africa/Lagos")
        self._user(apex, "apex.superadmin", "Bola", "Adebayo", "Group super admin")
        self._user(apex, "audit.admin", "Ngozi", "Adeyemi", "Head of Internal Audit", AUDIT_ADMIN)
        ada = self._user(apex, "auditor.ada", "Ada", "Okafor", "Senior internal auditor", AUDITOR)
        tunde = self._user(apex, "auditor.tunde", "Tunde", "Bello", "Internal auditor", AUDITOR)
        head_pay = self._user(apex, "head.payments", "Emeka", "Nwosu", "Head, Payments Operations")
        head_sec = self._user(apex, "head.infosec", "Kemi", "Adeola", "Head, Information Security")
        head_claims = self._user(apex, "head.claims", "Fatima", "Sule", "Head, Claims")
        chioma = self._user(apex, "officer.chioma", "Chioma", "Eze", "Payments officer")
        self._user(apex, "officer.ibrahim", "Ibrahim", "Musa", "Claims officer")
        audit_admin = User.objects.get(username="audit.admin")

        bank = self._node(apex, "Apex Bank Ltd", N.SUBSIDIARY)
        lagos = self._node(apex, "Lagos Island Branch", N.BRANCH, bank)
        ops = self._node(apex, "Operations Division", N.DIVISION, lagos)
        payments = self._node(apex, "Payments Operations", N.DEPARTMENT, ops, head_pay)
        self._node(apex, "Settlement Unit", N.UNIT, payments)
        self._node(apex, "Reconciliation Unit", N.UNIT, payments)
        tech = self._node(apex, "Technology Division", N.DIVISION, lagos)
        infosec = self._node(apex, "Information Security", N.DEPARTMENT, tech, head_sec)
        self._node(apex, "Identity & Access Unit", N.UNIT, infosec)

        insurance = self._node(apex, "Apex Insurance Ltd", N.SUBSIDIARY)
        abuja = self._node(apex, "Abuja Branch", N.BRANCH, insurance)
        uw = self._node(apex, "Underwriting & Claims Division", N.DIVISION, abuja)
        claims = self._node(apex, "Claims Department", N.DEPARTMENT, uw, head_claims)
        self._node(apex, "Claims Review Unit", N.UNIT, claims)

        today = tenant_today(apex)

        # F1 – action in progress, one action OVERDUE
        f1 = services.create_finding(
            actor=ada,
            department=payments,
            severity=Severity.HIGH,
            title="Payment approvals bypassed 14 times in Q2",
            description=(
                "Sample testing of 120 outgoing payments above NGN 50m found 14 released without the "
                "required second approval. The payment system allows supervisors to override the approval step."
            ),
        )
        self._go(f1, ada, "open")
        self._go(f1, audit_admin, "request_response")
        services.add_corrective_action(
            finding_id=f1.pk,
            actor=head_pay,
            owner=chioma,
            due_date=today - timedelta(days=5),
            title="Investigate the 14 bypassed payments",
            description="Confirm beneficiaries and any losses.",
        )
        services.add_corrective_action(
            finding_id=f1.pk,
            actor=head_pay,
            owner=head_pay,
            due_date=today + timedelta(days=21),
            title="Remove supervisor override from payment workflow",
            description="Change request with IT.",
        )
        self._go(f1, head_pay, "start_actions")

        # F2 – waiting for management response
        f2 = services.create_finding(
            actor=tunde,
            department=infosec,
            severity=Severity.CRITICAL,
            title="Privileged access reviews not performed on core banking",
            description="No evidence of quarterly privileged access recertification for 3 consecutive quarters.",
        )
        self._go(f2, tunde, "open")
        self._go(f2, audit_admin, "request_response")
        services.add_corrective_action(
            finding_id=f2.pk,
            actor=head_sec,
            owner=head_sec,
            due_date=today + timedelta(days=14),
            title="Recertify all privileged accounts",
            description="",
        )

        # F3 – draft
        services.create_finding(
            actor=ada,
            department=payments,
            severity=Severity.MODERATE,
            title="Vendor due diligence files incomplete",
            description="6 of 25 active payment vendors have no completed due diligence questionnaire on file.",
        )

        # F4 – open (insurance subsidiary)
        f4 = services.create_finding(
            actor=tunde,
            department=claims,
            severity=Severity.HIGH,
            title="Claims above approval limit paid without second signature",
            description="9 claims above NGN 10m were paid with a single signature in October.",
        )
        self._go(f4, tunde, "open")

        # F5 – verified (ready for close / reopen demo)
        f5 = services.create_finding(
            actor=ada,
            department=infosec,
            severity=Severity.LOW,
            title="Backup restoration tests not documented",
            description="Restoration tests are performed but results are not signed off or retained.",
        )
        self._go(f5, ada, "open")
        self._go(f5, audit_admin, "request_response")
        a = services.add_corrective_action(
            finding_id=f5.pk,
            actor=head_sec,
            owner=head_sec,
            due_date=today + timedelta(days=7),
            title="Introduce signed restoration test template",
            description="",
        )
        self._go(f5, head_sec, "start_actions")
        services.complete_corrective_action(
            action_id=a.pk, actor=head_sec, completion_note="Template v1.2 approved; Nov test signed."
        )
        self._go(f5, tunde, "verify")

        # F6 – all actions complete, ready to VERIFY (race-condition demo)
        f6 = services.create_finding(
            actor=ada,
            department=payments,
            severity=Severity.MODERATE,
            title="Cash vault dual-control log not maintained",
            description="Vault opening log had missing second signatures on 4 days in November.",
        )
        self._go(f6, ada, "open")
        self._go(f6, audit_admin, "request_response")
        b = services.add_corrective_action(
            finding_id=f6.pk,
            actor=head_pay,
            owner=chioma,
            due_date=today + timedelta(days=10),
            title="Retrain vault custodians on dual control",
            description="",
        )
        self._go(f6, head_pay, "start_actions")
        services.complete_corrective_action(
            action_id=b.pk, actor=chioma, completion_note="Training held 2 Dec; attendance sheet REF-778."
        )

        # ---------------- Beta Bank (London) – proves tenant isolation
        beta = Tenant.objects.create(name="Beta Bank", slug="beta", timezone="Europe/London")
        beta_auditor = self._user(beta, "beta.auditor", "Grace", "Hall", "Internal auditor", AUDITOR)
        beta_head = self._user(beta, "beta.head", "Oliver", "Grant", "Head of Treasury")
        bb = self._node(beta, "Beta Bank Plc", N.SUBSIDIARY)
        ho = self._node(beta, "Head Office", N.BRANCH, bb)
        bops = self._node(beta, "Operations", N.DIVISION, ho)
        treasury = self._node(beta, "Treasury", N.DEPARTMENT, bops, beta_head)
        services.create_finding(
            actor=beta_auditor,
            department=treasury,
            severity=Severity.HIGH,
            title="Treasury dealing limits breached without escalation",
            description="Two dealers exceeded limits; breaches were not escalated to the ALCO.",
        )

    def _print_credentials(self):
        rows = [
            ("admin", "Admin@12345", "Platform superuser – Django admin only (/admin/)"),
            ("audit.admin", PASSWORD, "Apex – Audit Admin (request_response, close)"),
            ("auditor.ada", PASSWORD, "Apex – Auditor (create, open, verify, reopen)"),
            ("auditor.tunde", PASSWORD, "Apex – Auditor (second auditor for the race demo)"),
            ("head.payments", PASSWORD, "Apex – Head of Payments Ops (finding owner)"),
            ("head.infosec", PASSWORD, "Apex – Head of Information Security (finding owner)"),
            ("head.claims", PASSWORD, "Apex – Head of Claims (finding owner)"),
            ("officer.chioma", PASSWORD, "Apex – corrective action owner"),
            ("apex.superadmin", PASSWORD, "Apex – group super admin, NO audit rights (gets 403)"),
            ("beta.auditor", PASSWORD, "Beta Bank – cannot see any Apex data (gets 404)"),
        ]
        self.stdout.write(self.style.SUCCESS("\nDemo data created. Log in at POST /api/v1/auth/token/\n"))
        for username, password, role in rows:
            self.stdout.write(f"  {username:<18} {password:<13} {role}")
        self.stdout.write("")
