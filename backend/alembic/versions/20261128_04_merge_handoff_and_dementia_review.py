"""Merge handoff provenance and dementia knowledge reviewer migrations.

Revision ID: 20261128_04_merge_handoff_and_dementia_review
Revises: 20261128_03_handoff_completion_provenance, 20261128_03_dementia_knowledge_review_assignments
"""
revision = "20261128_04_merge_handoff_and_dementia_review"
down_revision = (
    "20261128_03_handoff_completion_provenance",
    "20261128_03_dementia_knowledge_review_assignments",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
