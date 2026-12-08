"""Enforce significance review evidence eligibility at the PostgreSQL boundary.

Revision ID: 20261208_01_sig_review_evidence_guard
Revises: 20261206_08_merge_coordination_heads
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261208_01_sig_review_evidence_guard"
down_revision = "20261206_08_merge_coordination_heads"
branch_labels = None
depends_on = None

FUNCTION = "validate_significance_review_evidence"
TRIGGER = "trg_significance_review_evidence_guard"

RETIRED = (
    "deleted_by_caregiver", "deleted", "invalidated", "superseded",
    "withdrawn", "rejected", "retracted", "archived", "historical",
    "historical_only", "blocked",
)
UNUSABLE_EPISTEMIC = RETIRED + ("inferred", "assumed", "unsupported", "conflicting", "conflicted")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Significance review evidence validation requires PostgreSQL.")
    inspector = inspect(bind)
    for table in (
        "significance_assessments",
        "significance_assessment_evidence",
        "significance_assessment_review_events",
        "evidence",
        "evidence_review_records",
    ):
        if not inspector.has_table(table):
            raise RuntimeError(f"Required table {table} is missing.")
    evidence_columns = {column["name"] for column in inspector.get_columns("evidence")}
    for required in ("id", "person_id", "evidence_status", "epistemic_status"):
        if required not in evidence_columns:
            raise RuntimeError(f"evidence.{required} is required for review validation.")

    bind.execute(sa.text(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            selected_id text;
            live_status text;
            live_epistemic_status text;
            latest_review_type text;
            latest_review_at timestamptz;
            latest_review_count integer;
            latest_review_outcome text;
            evidence_count integer;
            distinct_evidence_count integer;
        BEGIN
            IF jsonb_typeof(NEW.evidence_ids::jsonb) IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION 'Significance review evidence references must be a JSON array'
                    USING ERRCODE = '23514';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM jsonb_array_elements(NEW.evidence_ids::jsonb) AS element(value)
                 WHERE jsonb_typeof(element.value) IS DISTINCT FROM 'string'
                    OR length(btrim(element.value #>> '{{}}')) = 0
            ) THEN
                RAISE EXCEPTION 'Significance review evidence references must be non-empty strings'
                    USING ERRCODE = '23514';
            END IF;

            SELECT count(*), count(DISTINCT value)
              INTO evidence_count, distinct_evidence_count
              FROM jsonb_array_elements_text(NEW.evidence_ids::jsonb) AS entries(value);
            IF evidence_count <> distinct_evidence_count THEN
                RAISE EXCEPTION 'Significance review evidence references must be unique'
                    USING ERRCODE = '23514';
            END IF;

            FOR selected_id IN
                SELECT value
                  FROM jsonb_array_elements_text(NEW.evidence_ids::jsonb) AS entries(value)
                 ORDER BY value
            LOOP
                IF NOT EXISTS (
                    SELECT 1
                      FROM significance_assessment_evidence dependency
                     WHERE dependency.assessment_id = NEW.assessment_id
                       AND dependency.person_id = NEW.person_id
                       AND dependency.source_type = 'evidence'
                       AND dependency.source_id = selected_id
                       AND lower(coalesce(dependency.source_status, '')) NOT IN ({", ".join(repr(x) for x in RETIRED)})
                ) THEN
                    RAISE EXCEPTION 'Significance review source is not eligible assessment evidence'
                        USING ERRCODE = '23514';
                END IF;

                SELECT lower(coalesce(evidence_status, '')),
                       lower(coalesce(epistemic_status, ''))
                  INTO live_status, live_epistemic_status
                  FROM evidence
                 WHERE id = selected_id
                   AND person_id = NEW.person_id
                 FOR KEY SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Significance review source is missing or belongs to another person'
                        USING ERRCODE = '23514';
                END IF;
                IF live_status IN ({", ".join(repr(x) for x in RETIRED)})
                   OR live_epistemic_status IN ({", ".join(repr(x) for x in UNUSABLE_EPISTEMIC)}) THEN
                    RAISE EXCEPTION 'Significance review source is no longer current evidence'
                        USING ERRCODE = '23514';
                END IF;

                FOR latest_review_type, latest_review_at IN
                    SELECT review_type, max(created_at)
                      FROM evidence_review_records
                     WHERE person_id = NEW.person_id
                       AND evidence_id = selected_id
                       AND review_type IN ('quality', 'reliability')
                     GROUP BY review_type
                LOOP
                    SELECT count(*), min(lower(outcome))
                      INTO latest_review_count, latest_review_outcome
                      FROM evidence_review_records
                     WHERE person_id = NEW.person_id
                       AND evidence_id = selected_id
                       AND review_type = latest_review_type
                       AND created_at = latest_review_at;
                    IF latest_review_count <> 1 THEN
                        RAISE EXCEPTION 'Ambiguous latest evidence review blocks significance review'
                            USING ERRCODE = '23514';
                    END IF;
                    IF (latest_review_type = 'quality' AND latest_review_outcome = 'insufficient')
                       OR (latest_review_type = 'reliability' AND latest_review_outcome = 'contested') THEN
                        RAISE EXCEPTION 'Adverse latest evidence review blocks significance review'
                            USING ERRCODE = '23514';
                    END IF;
                END LOOP;
            END LOOP;
            RETURN NEW;
        END;
        $$;
    """))
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {TRIGGER} ON significance_assessment_review_events"))
    bind.execute(sa.text(
        f"CREATE TRIGGER {TRIGGER} BEFORE INSERT ON significance_assessment_review_events "
        f"FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()"
    ))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Significance review evidence validation requires PostgreSQL.")
    bind.execute(sa.text(
        f"DROP TRIGGER IF EXISTS {TRIGGER} ON significance_assessment_review_events"
    ))
    bind.execute(sa.text(f"DROP FUNCTION IF EXISTS {FUNCTION}()"))
