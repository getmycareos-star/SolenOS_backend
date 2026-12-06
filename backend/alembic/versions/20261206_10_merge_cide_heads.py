"""Merge the CIDE and caregiver-adaptation migration heads.

Revision ID: 20261206_10_merge_cide_heads
Revises: 20261206_09_cide_engine, 20261206_09_caregiver_adaptation_profile_state
"""
revision = "20261206_10_merge_cide_heads"
down_revision = (
    "20261206_09_cide_engine",
    "20261206_09_caregiver_adaptation_profile_state",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Both parent migrations are additive and independently applied.
    pass


def downgrade() -> None:
    raise RuntimeError("Refusing to split coordinated CIDE and caregiver-adaptation schema history.")
