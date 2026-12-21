"""Separate owner activation from an administrator suspension."""

import sqlalchemy as sa

from alembic import op

revision = "91692c7242bd"
down_revision = "87e356f21acd"
branch_labels = None
depends_on = None

INACTIVE = {
    "agents": "NOT is_active",
    "channel_configs": "status != 'enabled'",
    "cron_jobs": "NOT is_active",
    "knowledge_bases": "NOT is_active",
    "graph_knowledge_bases": "NOT is_active",
    "mcp_servers": "NOT is_active",
    "remote_tools": "NOT is_active",
    "skills": "NOT is_public",
    "pet_packages": "status != 'active'",
}


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("agent_api_enabled", sa.Boolean(), nullable=False, server_default="true"),
    )
    for table, predicate in INACTIVE.items():
        op.add_column(
            table, sa.Column("is_suspended", sa.Boolean(), nullable=False, server_default="false")
        )
        op.create_check_constraint(
            f"ck_{table}_suspension", table, f"NOT is_suspended OR {predicate}"
        )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM tenants WHERE NOT agent_api_enabled)")
    ):
        raise RuntimeError("Permission data requires explicit review before rollback")
    for table in INACTIVE:
        if op.get_bind().scalar(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE is_suspended)")
        ):
            raise RuntimeError("Active suspensions require explicit review before rollback")
    for table in INACTIVE:
        op.drop_constraint(f"ck_{table}_suspension", table, type_="check")
        op.drop_column(table, "is_suspended")
    op.drop_column("tenants", "agent_api_enabled")
