"""Scope usage-event idempotency to the caregiver identity."""
from alembic import op
from sqlalchemy import inspect

revision = "20261205_13_usage_caregiver_idem"
down_revision = "20261205_12_invite_uq"
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Usage-event idempotency isolation requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("product_usage_events"):
        raise RuntimeError("Product usage event table is missing.")
    constraints = {item["name"] for item in inspector.get_unique_constraints("product_usage_events")}
    if "uq_product_usage_person_idem" in constraints:
        op.drop_constraint("uq_product_usage_person_idem", "product_usage_events", type_="unique")
    if "uq_product_usage_person_caregiver_idem" not in constraints:
        op.create_unique_constraint("uq_product_usage_person_caregiver_idem", "product_usage_events", ["person_id", "caregiver_id", "idempotency_key"])

def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Usage-event idempotency isolation requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table("product_usage_events"):
        return
    constraints = {item["name"] for item in inspector.get_unique_constraints("product_usage_events")}
    if "uq_product_usage_person_caregiver_idem" in constraints:
        op.drop_constraint("uq_product_usage_person_caregiver_idem", "product_usage_events", type_="unique")
    if "uq_product_usage_person_idem" not in constraints:
        op.create_unique_constraint("uq_product_usage_person_idem", "product_usage_events", ["person_id", "idempotency_key"])
