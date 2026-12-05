"""Enforce one pending caregiver invitation per person and recipient.

Expired pending rows are first transitioned to the terminal expired state.
If multiple live pending invitations already exist for one recipient, fail
closed and require explicit reconciliation rather than silently invalidating
a token that may already have been delivered.
"""
from alembic import op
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

    existing_indexes = {item["name"] for item in inspect(bind).get_indexes("caregiver_invitations")}
    if INDEX not in existing_indexes:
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
