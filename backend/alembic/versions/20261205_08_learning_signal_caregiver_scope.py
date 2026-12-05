"""Scope recurrence signals to the caregiver who generated their evidence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_08_learning_signal_caregiver_scope"
down_revision = "20261205_07_merge_scal_learning_heads"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning signal isolation requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("learning_signals"):
        raise RuntimeError("Learning signals table is missing.")

    # Existing signals combined multiple caregivers for the same person.
    # They are derived from immutable usage events, so discard and rebuild
    # them under the new caregiver-scoped key rather than misattribute evidence.
    op.execute("DELETE FROM learning_signals")

    columns = {c["name"] for c in inspect(bind).get_columns("learning_signals")}
    if "caregiver_id" not in columns:
        op.add_column(
            "learning_signals",
            sa.Column("caregiver_id", sa.String(36), nullable=True),
        )
        op.create_foreign_key(
            "fk_learning_signals_caregiver_id_caregivers",
            "learning_signals", "caregivers", ["caregiver_id"], ["id"],
            ondelete="CASCADE",
        )
        op.alter_column("learning_signals", "caregiver_id", nullable=False)

    constraints = {c["name"] for c in inspect(bind).get_unique_constraints("learning_signals")}
    if "uq_learning_signal_person_fingerprint" in constraints:
        op.drop_constraint("uq_learning_signal_person_fingerprint", "learning_signals", type_="unique")
    if "uq_learning_signal_person_caregiver_fingerprint" not in constraints:
        op.create_unique_constraint(
            "uq_learning_signal_person_caregiver_fingerprint",
            "learning_signals", ["person_id", "caregiver_id", "fingerprint"],
        )

    indexes = {x["name"] for x in inspect(bind).get_indexes("learning_signals")}
    if "ix_learning_signals_person_status" in indexes:
        op.drop_index("ix_learning_signals_person_status", table_name="learning_signals")
    if "ix_learning_signals_person_caregiver_status" not in indexes:
        op.create_index(
            "ix_learning_signals_person_caregiver_status",
            "learning_signals", ["person_id", "caregiver_id", "status"],
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning signal isolation requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("learning_signals"):
        return
    indexes = {x["name"] for x in inspect(bind).get_indexes("learning_signals")}
    if "ix_learning_signals_person_caregiver_status" in indexes:
        op.drop_index("ix_learning_signals_person_caregiver_status", table_name="learning_signals")
    constraints = {c["name"] for c in inspect(bind).get_unique_constraints("learning_signals")}
    if "uq_learning_signal_person_caregiver_fingerprint" in constraints:
        op.drop_constraint("uq_learning_signal_person_caregiver_fingerprint", "learning_signals", type_="unique")
    if "uq_learning_signal_person_fingerprint" not in constraints:
        op.create_unique_constraint(
            "uq_learning_signal_person_fingerprint", "learning_signals", ["person_id", "fingerprint"]
        )
    fks = {x["name"] for x in inspect(bind).get_foreign_keys("learning_signals")}
    if "fk_learning_signals_caregiver_id_caregivers" in fks:
        op.drop_constraint("fk_learning_signals_caregiver_id_caregivers", "learning_signals", type_="foreignkey")
    columns = {c["name"] for c in inspect(bind).get_columns("learning_signals")}
    if "caregiver_id" in columns:
        op.drop_column("learning_signals", "caregiver_id")
    indexes = {x["name"] for x in inspect(bind).get_indexes("learning_signals")}
    if "ix_learning_signals_person_status" not in indexes:
        op.create_index("ix_learning_signals_person_status", "learning_signals", ["person_id", "status"])
