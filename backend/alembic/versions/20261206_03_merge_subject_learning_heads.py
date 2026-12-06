"""Merge subject coverage and caregiver-learning migration branches.

Revision ID: 20261206_03_merge_subject_learning_heads
Revises: 20261206_02_subject_coverage, 20261205_14_learning_scope_indexes
"""
revision = "20261206_03_merge_subject_learning_heads"
down_revision = (
    "20261206_02_subject_coverage",
    "20261205_14_learning_scope_indexes",
)
branch_labels = None
depends_on = None


def upgrade():
    # Merge-only revision. Both parent branches must be applied before this
    # revision can become the single Alembic head.
    pass


def downgrade():
    # No schema operations are owned by this merge revision.
    pass
