"""Add indexed source lineage and reproducibility metadata to care significance.

Revision ID: 20261203_02_significance_lineage
Revises: 20261203_01_care_sig_review
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_02_significance_lineage"
down_revision = "20261203_01_care_sig_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care significance lineage requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("significance_assessments"):
        raise RuntimeError("Required significance_assessments table is missing.")

    columns = {column["name"] for column in inspector.get_columns("significance_assessments")}
    if "algorithm_version" not in columns:
        op.add_column(
            "significance_assessments",
            sa.Column("algorithm_version", sa.String(length=64), nullable=False,
                      server_default="legacy-unversioned"),
        )
    if "evidence_fingerprint" not in columns:
        op.add_column(
            "significance_assessments",
            sa.Column("evidence_fingerprint", sa.String(length=64), nullable=True),
        )
    if "reassessment_reason" not in columns:
        op.add_column(
            "significance_assessments",
            sa.Column("reassessment_reason", sa.String(length=80), nullable=True),
        )

    if not inspector.has_table("significance_assessment_evidence"):
        op.create_table(
            "significance_assessment_evidence",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("assessment_id", sa.String(),
                      sa.ForeignKey("significance_assessments.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("person_id", sa.String(),
                      sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("source_type", sa.String(length=64), nullable=False),
            sa.Column("source_id", sa.String(length=128), nullable=False),
            sa.Column("evidence_role", sa.String(length=48), nullable=False),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("temporal_precision", sa.String(length=24), nullable=False,
                      server_default="unknown"),
            sa.Column("source_status", sa.String(length=32), nullable=False),
            sa.Column("source_caregiver_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint(
                "assessment_id", "source_type", "source_id", "evidence_role",
                name="uq_significance_assessment_source_role",
            ),
        )
        op.create_index(
            "ix_sig_assessment_evidence_person_source",
            "significance_assessment_evidence",
            ["person_id", "source_type", "source_id"],
        )
        op.create_index(
            "ix_sig_assessment_evidence_assessment",
            "significance_assessment_evidence",
            ["assessment_id", "person_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care significance lineage requires PostgreSQL.")
    inspector = sa.inspect(bind)
    has_rows = False
    if inspector.has_table("significance_assessment_evidence"):
        has_rows = bind.execute(
            sa.text("SELECT 1 FROM significance_assessment_evidence LIMIT 1")
        ).first()
    if inspector.has_table("significance_assessments"):
        has_versioned_assessments = bind.execute(sa.text(
            "SELECT 1 FROM significance_assessments "
            "WHERE algorithm_version <> 'legacy-unversioned' "
            "OR evidence_fingerprint IS NOT NULL "
            "OR reassessment_reason IS NOT NULL LIMIT 1"
        )).first()
        if has_versioned_assessments:
            raise RuntimeError(
                "Cannot discard reproducibility metadata; export/reconcile it before downgrade."
            )
    if has_rows:
        raise RuntimeError(
            "Cannot discard significance evidence lineage; export/reconcile it first."
        )
    if inspector.has_table("significance_assessment_evidence"):
        op.drop_index(
            "ix_sig_assessment_evidence_assessment",
            table_name="significance_assessment_evidence",
        )
        op.drop_index(
            "ix_sig_assessment_evidence_person_source",
            table_name="significance_assessment_evidence",
        )
        op.drop_table("significance_assessment_evidence")

    columns = {column["name"] for column in sa.inspect(bind).get_columns("significance_assessments")}
    for column in ("reassessment_reason", "evidence_fingerprint", "algorithm_version"):
        if column in columns:
            op.drop_column("significance_assessments", column)
