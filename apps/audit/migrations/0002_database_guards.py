"""Database-level guarantees that no application code path can bypass.

1. ``audit_finding_guard`` trigger
   - new findings must start in 'draft'
   - a state change must be one of the six legal edges of the workflow
   - a state change must increment ``version`` (keeps optimistic locking honest)
   - ``tenant_id`` can never change
2. ``audit_history_append_only`` trigger – UPDATE and DELETE on history are rejected.
3. Composite foreign keys ``(tenant_id, x_id) → (tenant_id, id)`` – a finding, its
   department, its actions, the action owner and its history can never belong to
   different tenants, even if the application has a bug.

The list of legal edges is written out literally (migrations must be frozen snapshots).
``test_database_trigger_matches_transition_table`` fails if it ever drifts from
``apps.audit.state_machine.TRANSITIONS``.
"""

from django.db import migrations

FINDING_GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION audit_finding_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'draft' THEN
            RAISE EXCEPTION 'audit_finding: new findings must start in draft (got %)', NEW.state
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
        RAISE EXCEPTION 'audit_finding: tenant_id is immutable'
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.version < OLD.version THEN
        RAISE EXCEPTION 'audit_finding: version cannot go backwards (% -> %)', OLD.version, NEW.version
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF (OLD.state, NEW.state) NOT IN (
            ('draft', 'open'),
            ('open', 'management_response'),
            ('management_response', 'action_in_progress'),
            ('action_in_progress', 'verified'),
            ('verified', 'closed'),
            ('verified', 'open')
        ) THEN
            RAISE EXCEPTION 'audit_finding: illegal state transition % -> %', OLD.state, NEW.state
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.version <= OLD.version THEN
            RAISE EXCEPTION 'audit_finding: a state change must increment version'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER audit_finding_guard
    BEFORE INSERT OR UPDATE ON audit_finding
    FOR EACH ROW EXECUTE FUNCTION audit_finding_guard();
"""

FINDING_GUARD_REVERSE = """
DROP TRIGGER IF EXISTS audit_finding_guard ON audit_finding;
DROP FUNCTION IF EXISTS audit_finding_guard();
"""

HISTORY_APPEND_ONLY_SQL = r"""
CREATE OR REPLACE FUNCTION audit_history_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_findinghistory is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'check_violation';
END;
$$;

CREATE TRIGGER audit_history_append_only
    BEFORE UPDATE OR DELETE ON audit_findinghistory
    FOR EACH ROW EXECUTE FUNCTION audit_history_append_only();
"""

HISTORY_APPEND_ONLY_REVERSE = """
DROP TRIGGER IF EXISTS audit_history_append_only ON audit_findinghistory;
DROP FUNCTION IF EXISTS audit_history_append_only();
"""

COMPOSITE_FKS = [
    # (table, constraint name, local columns, referenced table)
    ("audit_finding", "finding_department_same_tenant_fk", "tenant_id, department_id", "tenancy_orgnode"),
    ("audit_correctiveaction", "action_finding_same_tenant_fk", "tenant_id, finding_id", "audit_finding"),
    ("audit_correctiveaction", "action_owner_same_tenant_fk", "tenant_id, owner_id", "accounts_user"),
    ("audit_findinghistory", "history_finding_same_tenant_fk", "tenant_id, finding_id", "audit_finding"),
    ("audit_aiinteraction", "ai_finding_same_tenant_fk", "tenant_id, finding_id", "audit_finding"),
]

COMPOSITE_FK_SQL = "\n".join(
    f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({cols}) REFERENCES {ref} (tenant_id, id);"
    for table, name, cols, ref in COMPOSITE_FKS
)
COMPOSITE_FK_REVERSE = "\n".join(
    f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name};" for table, name, _, _ in COMPOSITE_FKS
)


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0001_initial"),
        ("tenancy", "0001_initial"),
        ("accounts", "0002_initial"),
    ]

    operations = [
        migrations.RunSQL(FINDING_GUARD_SQL, FINDING_GUARD_REVERSE),
        migrations.RunSQL(HISTORY_APPEND_ONLY_SQL, HISTORY_APPEND_ONLY_REVERSE),
        migrations.RunSQL(COMPOSITE_FK_SQL, COMPOSITE_FK_REVERSE),
    ]
