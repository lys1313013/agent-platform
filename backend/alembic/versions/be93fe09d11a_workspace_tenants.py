"""Scope new workspaces to their tenant. Existing storage keeps its original IDs."""

import sqlalchemy as sa

from alembic import op

revision = "be93fe09d11a"
down_revision = "b3bf9947d510"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("tenant_id", sa.Uuid()))
    op.create_index(
        "uq_workspace_default_tenant",
        "workspaces",
        ["user_id", "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_default AND tenant_id IS NOT NULL"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM workspaces WHERE tenant_id IS NOT NULL)")
    ):
        raise RuntimeError("Cannot remove tenant ownership from existing workspaces")
    op.drop_index("uq_workspace_default_tenant", table_name="workspaces")
    op.drop_column("workspaces", "tenant_id")
