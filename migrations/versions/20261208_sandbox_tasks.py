"""Persist bounded, workspace-scoped classroom submissions separately from audit records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "20261208_sandbox_tasks"
down_revision = "20261125_file_workflow"
branch_labels = None
depends_on = None


def upgrade():
    queue = op.create_table("nlp_sandbox_task_queue", sa.Column("id", sa.Integer(), primary_key=True))
    op.bulk_insert(queue, [{"id": 1}])
    identifier = sa.String(36, collation="ascii_bin")
    op.create_table(
        "nlp_sandbox_tasks",
        sa.Column("id", identifier, primary_key=True),
        sa.Column("owner_user_id", identifier, sa.ForeignKey("nlp_users.id"), nullable=False),
        sa.Column("workspace_id", identifier, sa.ForeignKey("nlp_workspaces.id"), nullable=False),
        sa.Column("auth_session_id", identifier, nullable=False),
        sa.Column("active_owner_id", identifier),
        sa.Column("request_key", sa.String(128, collation="ascii_bin"), nullable=False),
        sa.Column("source", mysql.MEDIUMTEXT()),
        sa.Column("source_hash", sa.String(64), nullable=False),
        sa.Column("resource_profile", sa.String(16), nullable=False),
        sa.Column("heavy_slot", sa.Integer()),
        sa.Column("peak_memory_bytes", mysql.BIGINT(unsigned=True)),
        sa.Column("dispatched_at", mysql.DATETIME(fsp=6)),
        sa.Column("input_files", sa.JSON()),
        sa.Column("authorization_version", sa.Integer(), nullable=False),
        sa.Column("claim_id", identifier),
        sa.Column("claim_until", mysql.DATETIME(fsp=6)),
        sa.Column("cleanup_pending", sa.Boolean(), nullable=False),
        sa.Column("output_truncated", sa.Boolean(), nullable=False),
        sa.Column("queue_slot", sa.Integer()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("wait_until", mysql.DATETIME(fsp=6), nullable=False),
        sa.UniqueConstraint("owner_user_id", "workspace_id", "request_key", name="uq_sandbox_task_request"),
        sa.UniqueConstraint("active_owner_id", name="uq_sandbox_task_active_owner"),
        sa.UniqueConstraint("heavy_slot", name="uq_sandbox_task_heavy_slot"),
        sa.UniqueConstraint("queue_slot", name="uq_sandbox_task_queue_slot"),
    )
    op.create_index("ix_sandbox_task_dispatch", "nlp_sandbox_tasks", ["status", "created_at", "id"])


def downgrade():
    op.drop_table("nlp_sandbox_tasks")
    op.drop_table("nlp_sandbox_task_queue")
