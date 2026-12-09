"""Compatibility revision after the joint workload allocation migration.

The allocation column and constraints are owned by 20261209_03_jwa.
This revision intentionally performs no schema mutation.
"""
revision = "20261209_04_joint_time_allocation"
down_revision = "20261209_03_jwa"
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
