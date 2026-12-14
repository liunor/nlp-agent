"""Apply table comments to existing classroom sandbox installations."""

from alembic import op


revision = "20261214_classroom_comments"
down_revision = "20261213_classroom_inputs"
branch_labels = None
depends_on = None


COMMENTS = {
    "nlp_sandbox_classroom_queue": "课堂沙箱任务入队与领取的并发协调记录。",
    "nlp_sandbox_classroom_tasks": "课堂沙箱任务、输入快照、执行状态与结果确认记录。",
}


def upgrade() -> None:
    for table, comment in COMMENTS.items():
        op.create_table_comment(table, comment)


def downgrade() -> None:
    for table, comment in COMMENTS.items():
        op.drop_table_comment(table, existing_comment=comment)
