"""Persist SolenOS-owned dialogue continuity separately from care facts."""

from alembic import op
import sqlalchemy as sa

revision = "20261216_03_conversation_dialogue_state"
down_revision = "20261216_02_care_recovery_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Conversation dialogue state requires PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("conversation_sessions"):
        raise RuntimeError("conversation_sessions is missing")
    columns = {item["name"] for item in inspector.get_columns("conversation_sessions")}
    if "dialogue_state_json" not in columns:
        op.add_column(
            "conversation_sessions",
            sa.Column(
                "dialogue_state_json",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
        )
    columns = {item["name"] for item in sa.inspect(bind).get_columns("conversation_sessions")}
    if "dialogue_state_json" not in columns:
        raise RuntimeError("conversation_sessions.dialogue_state_json was not created")


def downgrade() -> None:
    # Preserve dialogue continuity history; rollback must not erase user context.
    return
