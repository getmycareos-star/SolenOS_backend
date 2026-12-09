"""Add structured respite request metadata to caregiver handoffs."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_06_respite_handoff"
down_revision = "20261209_05_merge_capacity_learning_heads"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Structured respite handoffs require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_handoffs"):
        raise RuntimeError("Caregiver handoffs table is required.")
    columns = {item["name"] for item in inspector.get_columns("caregiver_handoffs")}
    if "handoff_kind" not in columns:
        op.add_column(
            "caregiver_handoffs",
            sa.Column("handoff_kind", sa.String(length=24), nullable=False, server_default="responsibility"),
        )
    if "support_scope" not in columns:
        op.add_column("caregiver_handoffs", sa.Column("support_scope", sa.String(length=40), nullable=True))
    if "planned_duration_hours" not in columns:
        op.add_column("caregiver_handoffs", sa.Column("planned_duration_hours", sa.Integer(), nullable=True))
    check_definitions = {
        item["name"]: item.get("sqltext", "")
        for item in sa.inspect(bind).get_check_constraints("caregiver_handoffs")
    }
    checks = set(check_definitions)
    existing_respite_check = check_definitions.get("ck_caregiver_handoff_respite_fields", "")
    normalized_respite_check = existing_respite_check.replace('"', "").lower()
    if "support_scope is not null" not in normalized_respite_check or "planned_duration_hours is not null" not in normalized_respite_check:
        if "ck_caregiver_handoff_respite_fields" in checks:
            op.drop_constraint("ck_caregiver_handoff_respite_fields", "caregiver_handoffs", type_="check")
        checks.discard("ck_caregiver_handoff_respite_fields")
    if "ck_caregiver_handoff_kind" not in checks:
        op.create_check_constraint(
            "ck_caregiver_handoff_kind",
            "caregiver_handoffs",
            "handoff_kind IN ('responsibility','respite')",
        )
    if "ck_caregiver_handoff_respite_fields" not in checks:
        op.create_check_constraint(
            "ck_caregiver_handoff_respite_fields",
            "caregiver_handoffs",
            "(handoff_kind = 'respite' AND support_scope IS NOT NULL AND support_scope IN ('night_supervision','daily_care','personal_care','medication_support','transport','appointment_support','other') AND planned_duration_hours IS NOT NULL AND planned_duration_hours BETWEEN 1 AND 168) OR (handoff_kind = 'responsibility' AND support_scope IS NULL AND planned_duration_hours IS NULL)",
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Structured respite handoffs require PostgreSQL.")
    existing = bind.execute(sa.text(
        "SELECT 1 FROM caregiver_handoffs WHERE handoff_kind = 'respite' LIMIT 1"
    )).first()
    if existing is not None:
        raise RuntimeError("Cannot downgrade while structured respite requests exist; preserve the request records.")
    op.drop_constraint("ck_caregiver_handoff_respite_fields", "caregiver_handoffs", type_="check")
    op.drop_constraint("ck_caregiver_handoff_kind", "caregiver_handoffs", type_="check")
    op.drop_column("caregiver_handoffs", "planned_duration_hours")
    op.drop_column("caregiver_handoffs", "support_scope")
    op.drop_column("caregiver_handoffs", "handoff_kind")
