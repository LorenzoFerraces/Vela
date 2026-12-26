"""webhook delivery project nullable

Revision ID: 0028_webhook_delivery_null
Revises: 0027_group_c_lifecycle
"""

import sqlalchemy as sa

from alembic import op

revision = "0028_webhook_delivery_null"
down_revision = "0027_group_c_lifecycle"
branch_labels = None
depends_on = None

ORIGINAL_FK_NAME = "github_webhook_deliveries_project_id_fkey"
SET_NULL_FK_NAME = "fk_github_webhook_deliveries_project_id_set_null"


def upgrade() -> None:
    bind = op.get_bind()
    existing = next(
        (
            foreign_key["name"]
            for foreign_key in sa.inspect(bind).get_foreign_keys(
                "github_webhook_deliveries"
            )
            if foreign_key["constrained_columns"] == ["project_id"]
        ),
        None,
    )
    if existing is None:
        raise RuntimeError("github_webhook_deliveries project FK not found")
    op.drop_constraint(existing, "github_webhook_deliveries", type_="foreignkey")
    op.alter_column(
        "github_webhook_deliveries", "project_id", existing_type=sa.Uuid(), nullable=True
    )
    op.create_foreign_key(
        SET_NULL_FK_NAME,
        "github_webhook_deliveries",
        "projects",
        ["project_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("DELETE FROM github_webhook_deliveries WHERE project_id IS NULL"))
    op.drop_constraint(
        SET_NULL_FK_NAME, "github_webhook_deliveries", type_="foreignkey"
    )
    op.alter_column(
        "github_webhook_deliveries", "project_id", existing_type=sa.Uuid(), nullable=False
    )
    op.create_foreign_key(
        ORIGINAL_FK_NAME,
        "github_webhook_deliveries",
        "projects",
        ["project_id"],
        ["id"],
        ondelete="CASCADE",
    )
