"""webhook retry head sha

Revision ID: 0030_webhook_retry_head
Revises: 0029_preview_cleanup_queue
"""

import sqlalchemy as sa

from alembic import op

revision = "0030_webhook_retry_head"
down_revision = "0029_preview_cleanup_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "github_webhook_deliveries",
        sa.Column("retry_head_sha", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("github_webhook_deliveries", "retry_head_sha")
