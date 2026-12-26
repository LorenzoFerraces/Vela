"""deploy job heartbeat

Revision ID: 0031_deploy_job_heartbeat
Revises: 0030_webhook_retry_head
"""

import sqlalchemy as sa

from alembic import op

revision = "0031_deploy_job_heartbeat"
down_revision = "0030_webhook_retry_head"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "deploy_jobs",
        sa.Column(
            "heartbeat_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )
    op.execute(
        "UPDATE deploy_jobs SET heartbeat_at = CURRENT_TIMESTAMP "
        "WHERE status = 'in_progress'"
    )
    op.create_index("ix_deploy_jobs_heartbeat_at", "deploy_jobs", ["heartbeat_at"])


def downgrade() -> None:
    op.drop_index("ix_deploy_jobs_heartbeat_at", table_name="deploy_jobs")
    op.drop_column("deploy_jobs", "heartbeat_at")
