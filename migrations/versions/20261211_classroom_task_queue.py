"""Create workspace-scoped classroom task storage."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "20261211_classroom_task_queue"
down_revision = "20261125_file_workflow"
branch_labels = None
depends_on = None


def upgrade():
    queue = op.create_table(
        "nlp_sandbox_classroom_queue", sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False)
    )
    op.bulk_insert(queue, [{"id": 1}])
    identifier = sa.String(36, collation="ascii_bin")
    request_identifier = sa.String(128, collation="ascii_bin")
    op.create_table(
        "nlp_sandbox_classroom_tasks",
        sa.Column("id", identifier, primary_key=True),
        sa.Column("owner_user_id", identifier, sa.ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", identifier, sa.ForeignKey("nlp_workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("auth_session_id", request_identifier, nullable=False),
        sa.Column("authorization_version", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("active_owner_id", identifier),
        sa.Column("request_key", request_identifier, nullable=False),
        sa.Column("source", mysql.MEDIUMTEXT()),
        sa.Column("source_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("wait_until", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("attempt_id", identifier),
        sa.Column("runner_id", request_identifier),
        sa.Column("runner_epoch", request_identifier),
        sa.Column("attempt_deadline", mysql.DATETIME(fsp=6)),
        sa.Column("start_requested", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("output", sa.JSON()),
        sa.Column("artifact_ids", sa.JSON()),
        sa.Column("exit_reason", sa.String(32)),
        sa.Column("result_ack_pending", sa.Boolean(), server_default="0", nullable=False),
        sa.UniqueConstraint("owner_user_id", "workspace_id", "request_key", name="uq_sandbox_classroom_request"),
        sa.UniqueConstraint("active_owner_id", name="uq_sandbox_classroom_active_owner"),
    )
    op.create_index("ix_sandbox_classroom_dispatch", "nlp_sandbox_classroom_tasks", ["status", "created_at", "id"])
    op.create_index("ix_sandbox_classroom_expiry", "nlp_sandbox_classroom_tasks", ["status", "wait_until"])
    op.create_index("ix_sandbox_classroom_runner", "nlp_sandbox_classroom_tasks", ["runner_id", "runner_epoch", "status"])


def downgrade():
    op.drop_table("nlp_sandbox_classroom_tasks")
    op.drop_table("nlp_sandbox_classroom_queue")
