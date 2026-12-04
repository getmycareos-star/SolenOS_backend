"""Add event-time precision and permit genuinely unknown event times.
Revision ID: 20261129_03_historical_event_time_precision
Revises: 20261129_02_uncertainty_assessment_scope_index
"""
from alembic import op
import sqlalchemy as sa

revision = "20261129_03_historical_event_time_precision"
down_revision = "20261129_02_uncertainty_assessment_scope_index"
branch_labels = None
depends_on = None
_TABLES = ("care_events", "evidence", "evidence_observations")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Historical event-time precision requires PostgreSQL.")

    inspector = sa.inspect(bind)
    for table in _TABLES:
        if not inspector.has_table(table):
            raise RuntimeError(f"Required temporal source table is missing: {table}")

        cols = {column["name"] for column in inspector.get_columns(table)}

        # Some production databases were stamped at an earlier care-domain
        # reconciliation revision with a deliberately minimal legacy
        # care_events/evidence table. Base.metadata.create_all(checkfirst=True)
        # does not add columns to an existing table. Add the nullable
        # provenance column before the backfill below rather than assuming the
        # ORM's current schema already exists.
        if table in ("care_events", "evidence") and "time_provenance" not in cols:
            op.add_column(table, sa.Column("time_provenance", sa.String(), nullable=True))
            cols.add("time_provenance")

        if "occurred_at_precision" not in cols:
            op.add_column(
                table,
                sa.Column(
                    "occurred_at_precision",
                    sa.String(24),
                    nullable=False,
                    server_default="legacy_unverified",
                ),
            )

        if table == "care_events":
            bind.execute(sa.text("""UPDATE care_events SET occurred_at_precision = CASE
                    WHEN time_provenance IN ('caregiver_reported_at', 'caregiver_reported_event_time') THEN 'exact'
                    WHEN time_provenance = 'caregiver_reported_date' THEN 'date'
                    WHEN time_provenance = 'caregiver_reported_approximate' THEN 'approximate'
                    WHEN occurred_at IS NULL THEN 'unknown'
                    ELSE 'legacy_unverified' END
                WHERE occurred_at_precision = 'legacy_unverified'"""))
            op.alter_column(
                "care_events",
                "occurred_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=True,
            )
        elif table == "evidence":
            bind.execute(sa.text("""UPDATE evidence SET occurred_at_precision = CASE
                    WHEN time_provenance IN ('caregiver_reported_at', 'caregiver_reported_event_time') THEN 'exact'
                    WHEN time_provenance = 'caregiver_reported_date' THEN 'date'
                    WHEN time_provenance = 'caregiver_reported_approximate' THEN 'approximate'
                    WHEN occurred_at IS NULL THEN 'unknown'
                    ELSE 'legacy_unverified' END
                WHERE occurred_at_precision = 'legacy_unverified'"""))
        # Existing evidence_observations are append-only at the database layer.
        # Keep legacy rows marked legacy_unverified; do not mutate source history.

    idx = {item["name"] for item in sa.inspect(bind).get_indexes("care_events")}
    if "ix_care_events_person_event_recorded" not in idx:
        op.create_index(
            "ix_care_events_person_event_recorded",
            "care_events",
            ["person_id", "occurred_at", "recorded_at"],
        )

    idx = {item["name"] for item in sa.inspect(bind).get_indexes("evidence")}
    if "ix_evidence_person_event_recorded" not in idx:
        op.create_index(
            "ix_evidence_person_event_recorded",
            "evidence",
            ["person_id", "occurred_at", "ingested_at"],
        )


def downgrade() -> None:
    raise RuntimeError("Refusing to remove historical event-time precision.")
