"""Index caregiver-scoped product learning queries."""
from alembic import op
from sqlalchemy import inspect

revision = "20261205_14_learning_scope_indexes"
down_revision = "20261205_13_usage_caregiver_idem"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning query indexes require PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("product_usage_events") or not inspector.has_table("product_feedback"):
        raise RuntimeError("Learning tables are missing.")
    usage_indexes = {item["name"] for item in inspector.get_indexes("product_usage_events")}
    for name in ("ix_product_usage_person_time", "ix_product_usage_person_workflow_time"):
        if name in usage_indexes:
            op.drop_index(name, table_name="product_usage_events")
    usage_indexes = {item["name"] for item in inspect(bind).get_indexes("product_usage_events")}
    definitions = (
        ("ix_product_usage_person_caregiver_time", ["person_id", "caregiver_id", "occurred_at"]),
        ("ix_product_usage_person_caregiver_workflow_time", ["person_id", "caregiver_id", "workflow", "occurred_at"]),
        ("ix_product_usage_person_caregiver_received", ["person_id", "caregiver_id", "received_at"]),
    )
    for name, columns in definitions:
        if name not in usage_indexes:
            op.create_index(name, "product_usage_events", columns)
    feedback_indexes = {item["name"] for item in inspect(bind).get_indexes("product_feedback")}
    if "ix_product_feedback_person_created" in feedback_indexes:
        op.drop_index("ix_product_feedback_person_created", table_name="product_feedback")
    if "ix_product_feedback_person_caregiver_created" not in feedback_indexes:
        op.create_index("ix_product_feedback_person_caregiver_created", "product_feedback", ["person_id", "caregiver_id", "created_at"])


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Learning query indexes require PostgreSQL.")
    inspector = inspect(bind)
    if inspector.has_table("product_usage_events"):
        indexes = {item["name"] for item in inspector.get_indexes("product_usage_events")}
        for name in ("ix_product_usage_person_caregiver_time", "ix_product_usage_person_caregiver_workflow_time", "ix_product_usage_person_caregiver_received"):
            if name in indexes:
                op.drop_index(name, table_name="product_usage_events")
        indexes = {item["name"] for item in inspect(bind).get_indexes("product_usage_events")}
        if "ix_product_usage_person_time" not in indexes:
            op.create_index("ix_product_usage_person_time", "product_usage_events", ["person_id", "occurred_at"])
        if "ix_product_usage_person_workflow_time" not in indexes:
            op.create_index("ix_product_usage_person_workflow_time", "product_usage_events", ["person_id", "workflow", "occurred_at"])
    if inspector.has_table("product_feedback"):
        indexes = {item["name"] for item in inspect(bind).get_indexes("product_feedback")}
        if "ix_product_feedback_person_caregiver_created" in indexes:
            op.drop_index("ix_product_feedback_person_caregiver_created", table_name="product_feedback")
        if "ix_product_feedback_person_created" not in indexes:
            op.create_index("ix_product_feedback_person_created", "product_feedback", ["person_id", "created_at"])
