"""preview cleanup queue

Revision ID: 0029_preview_cleanup_queue
Revises: 0028_webhook_delivery_null
"""

import sqlalchemy as sa

from alembic import op

revision = "0029_preview_cleanup_queue"
down_revision = "0028_webhook_delivery_null"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "preview_deploys",
        sa.Column("cleanup_queue", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("preview_deploys", "cleanup_queue")
