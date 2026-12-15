"""Persist immutable classroom inputs and scheduling decisions."""

from alembic import op
import sqlalchemy as sa

revision = "20261213_classroom_inputs"
down_revision = "20261211_classroom_task_queue"
branch_labels = None
depends_on = None
TABLE = "nlp_sandbox_classroom_tasks"


def upgrade():
    op.add_column(TABLE, sa.Column("input_hash", sa.String(64)))
    op.add_column(TABLE, sa.Column("input_snapshot", sa.JSON()))
    op.add_column(TABLE, sa.Column("claim_epoch", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(TABLE, sa.Column("profile_version", sa.String(32), nullable=False, server_default="python-base"))
    op.add_column(TABLE, sa.Column("execution_backend", sa.String(32), nullable=False, server_default="resident_runner"))
    op.execute("UPDATE nlp_sandbox_classroom_tasks SET claim_epoch = 1 WHERE attempt_id IS NOT NULL")


def downgrade():
    for name in ("execution_backend", "profile_version", "claim_epoch", "input_snapshot", "input_hash"):
        op.drop_column(TABLE, name)
