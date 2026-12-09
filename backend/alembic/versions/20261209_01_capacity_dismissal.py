"""Allow caregiver-owned check-in dismissal cooldown events."""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_capacity_dismissal"
down_revision = "20261208_04_learning_reviewers"
branch_labels = None
depends_on = None

OLD_TYPES = (
    "'capacity_check_in', 'burden_source_reported', 'support_changed', "
    "'responsibility_changed', 'adaptation_feedback', 'recovery_reported', 'profile_corrected'"
)
NEW_TYPES = OLD_TYPES + ", 'capacity_check_in_dismissed'"


def _replace_constraint(expression: str) -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver capacity dismissal requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_adaptation_events"):
        raise RuntimeError("Caregiver adaptation events table is required.")
    checks = {item["name"]: item for item in inspector.get_check_constraints("caregiver_adaptation_events")}
    name = "ck_caregiver_adaptation_event_type"
    if name in checks:
        current = checks[name].get("sqltext", "")
        if "capacity_check_in_dismissed" in current and "capacity_check_in_dismissed" in expression:
            return
        op.drop_constraint(name, "caregiver_adaptation_events", type_="check")
    op.create_check_constraint(
        name,
        "caregiver_adaptation_events",
        f"event_type IN ({expression})",
    )


def upgrade():
    _replace_constraint(NEW_TYPES)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver capacity dismissal requires PostgreSQL.")
    existing = bind.execute(sa.text(
        "SELECT 1 FROM caregiver_adaptation_events "
        "WHERE event_type = 'capacity_check_in_dismissed' LIMIT 1"
    )).first()
    if existing is not None:
        raise RuntimeError(
            "Cannot downgrade while caregiver dismissal history exists; preserve the audit events."
        )
    _replace_constraint(OLD_TYPES)
