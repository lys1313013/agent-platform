"""Identify the default persistent cloud browser profile per tenant and user."""

import sqlalchemy as sa

from alembic import op

revision = "a9c62b84d701"
down_revision = "8b7acf90e142"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cloud_browser_profiles",
        sa.Column("is_default", sa.Boolean(), server_default=sa.false(), nullable=False),
        if_not_exists=True,
    )
    op.create_index(
        "uq_cloud_browser_default_profile",
        "cloud_browser_profiles",
        ["tenant_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("is_default AND status <> 'deleted'"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("uq_cloud_browser_default_profile", table_name="cloud_browser_profiles")
    op.drop_column("cloud_browser_profiles", "is_default")
