"""Enforce one pending caregiver invitation per person and recipient.

Expired pending rows are first transitioned to the terminal expired state.
If multiple live pending invitations already exist for one recipient, fail
closed and require explicit reconciliation rather than silently invalidating
a token that may already have been delivered.
"""
from alembic import op
import re
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_12_invite_uq"
down_revision = "20261205_11_scal_trunc"
branch_labels = None
depends_on = None

INDEX = "uq_caregiver_invitation_pending_recipient"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver invitation uniqueness requires PostgreSQL.")
    if not inspect(bind).has_table("caregiver_invitations"):
        raise RuntimeError("Caregiver invitation table is missing.")

    bind.execute(sa.text("""
        UPDATE caregiver_invitations
        SET status = 'expired'
        WHERE status = 'pending'
          AND expires_at <= now()
    """))

    duplicate_groups = bind.execute(sa.text("""
        SELECT count(*)
        FROM (
            SELECT person_id, email_normalized
            FROM caregiver_invitations
            WHERE status = 'pending'
            GROUP BY person_id, email_normalized
            HAVING count(*) > 1
        ) AS duplicates
    """)).scalar_one()
    if duplicate_groups:
        raise RuntimeError(
            "Cannot enforce one pending caregiver invitation per recipient: "
            f"{duplicate_groups} duplicate recipient group(s) require explicit reconciliation."
        )

    existing = bind.execute(sa.text("""
        SELECT index_metadata.indisunique AS is_unique,
               pg_get_indexdef(index_metadata.indexrelid) AS definition,
               pg_get_expr(index_metadata.indpred, index_metadata.indrelid) AS predicate,
               ARRAY(
                   SELECT pg_get_indexdef(index_metadata.indexrelid, key_position, true)
                   FROM generate_series(1, index_metadata.indnkeyatts) AS key_position
                   ORDER BY key_position
               ) AS key_columns
        FROM pg_index AS index_metadata
        JOIN pg_class AS index_relation ON index_relation.oid = index_metadata.indexrelid
        JOIN pg_namespace AS namespace ON namespace.oid = index_relation.relnamespace
        WHERE namespace.nspname = current_schema()
          AND index_relation.relname = :index_name
    """), {"index_name": INDEX}).mappings().first()

    if existing:
        definition = (existing["definition"] or "").lower()
        predicate = re.sub(
            r"[()\\s]", "", (existing["predicate"] or "").lower()
        ).replace("::text", "").replace("::character varying", "")
        if (
            not existing["is_unique"]
            or list(existing["key_columns"] or []) != ["person_id", "email_normalized"]
            or predicate != "status='pending'"
        ):
            raise RuntimeError(
                "Existing caregiver invitation index has the expected name but the wrong definition."
            )
    else:
        op.create_index(
            INDEX,
            "caregiver_invitations",
            ["person_id", "email_normalized"],
            unique=True,
            postgresql_where=sa.text("status = 'pending'"),
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver invitation uniqueness requires PostgreSQL.")
    if inspect(bind).has_table("caregiver_invitations"):
        indexes = {item["name"] for item in inspect(bind).get_indexes("caregiver_invitations")}
        if INDEX in indexes:
            op.drop_index(INDEX, table_name="caregiver_invitations")
