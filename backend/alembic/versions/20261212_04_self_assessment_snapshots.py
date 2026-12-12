"""Persist evidence-bound self-assessment snapshots."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_04_self_assessment_snapshots"
down_revision = "20261212_03_merge_calendar_cuaf"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("self_assessment_snapshots"):
        op.create_table(
            "self_assessment_snapshots",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(36), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("engine_version", sa.String(80), nullable=False),
            sa.Column("registry_version", sa.String(40), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("source_revision", sa.String(80), nullable=True),
            sa.Column("evidence_manifest", sa.JSON(), nullable=False),
            sa.Column("assessment", sa.JSON(), nullable=False),
            sa.Column("assessed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "caregiver_id", "fingerprint", name="uq_self_assessment_scope_fingerprint"),
            sa.CheckConstraint("status IN ('unknown','insufficient_evidence','partial','operational','degraded','blocked')", name="ck_self_assessment_status"),
        )
    existing = {i["name"] for i in sa.inspect(bind).get_indexes("self_assessment_snapshots")}
    if "ix_self_assessment_scope_created" not in existing:
        op.create_index("ix_self_assessment_scope_created", "self_assessment_snapshots", ["person_id", "caregiver_id", "created_at"])
    if "ix_self_assessment_engine_created" not in existing:
        op.create_index("ix_self_assessment_engine_created", "self_assessment_snapshots", ["engine_version", "created_at"])


def downgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("self_assessment_snapshots"):
        op.drop_table("self_assessment_snapshots")
