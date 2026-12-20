"""Index cross-session Companion dialogue retrieval without storing derived memory.

Revision ID: 20261220_01_dialogue_search
Revises: 20261216_03_dialogue_state
Create Date: 2026-12-20
"""
from alembic import op
import sqlalchemy as sa

revision = "20261220_01_dialogue_search"
down_revision = "20261216_03_dialogue_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name
    if dialect_name not in {"postgresql", "sqlite"}:
        raise RuntimeError("Companion dialogue search supports PostgreSQL production and SQLite local tests only.")

    inspector = sa.inspect(bind)
    if not inspector.has_table("conversation_messages") or not inspector.has_table("conversation_sessions"):
        raise RuntimeError("Conversation tables are required before dialogue search can be indexed.")

    if dialect_name == "postgresql":
        op.execute("""
            CREATE INDEX IF NOT EXISTS ix_conversation_messages_content_fts
            ON conversation_messages
            USING GIN (to_tsvector('english'::regconfig, coalesce(content, ''::text)))
        """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_conversation_messages_session_role_created
        ON conversation_messages (session_id, role, created_at DESC, id DESC)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_conversation_sessions_person_caregiver
        ON conversation_sessions (person_id, caregiver_id, id)
    """)

    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("conversation_messages")}
    required = {"ix_conversation_messages_session_role_created"}
    if dialect_name == "postgresql":
        required.add("ix_conversation_messages_content_fts")
    if not required.issubset(indexes):
        raise RuntimeError("One or more Companion dialogue retrieval indexes were not created.")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name not in {"postgresql", "sqlite"}:
        return
    op.execute("DROP INDEX IF EXISTS ix_conversation_sessions_person_caregiver")
    op.execute("DROP INDEX IF EXISTS ix_conversation_messages_session_role_created")
    if bind.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_conversation_messages_content_fts")
