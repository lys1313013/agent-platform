"""Separate tenant administration and resource ownership from platform roles."""

import sqlalchemy as sa

from alembic import op

revision = "2b570f64ec01"
down_revision = "80ea28332137"
branch_labels = None
depends_on = None

CONNECTIONS = ("mcp_servers", "remote_tools")
RESOURCES = ("agents", "knowledge_bases", "graph_knowledge_bases", "channel_configs", *CONNECTIONS)


def upgrade() -> None:
    # No projection of users.role or users.tenant_id into a new admin grant.
    op.add_column(
        "tenant_memberships",
        sa.Column("role", sa.String(16), nullable=False, server_default="member"),
    )
    op.create_check_constraint(
        "ck_membership_role", "tenant_memberships", "role IN ('member', 'admin')"
    )
    op.add_column("tenants", sa.Column("monthly_token_limit", sa.BigInteger()))
    op.add_column("tenants", sa.Column("active_job_limit", sa.Integer()))
    op.add_column("skills", sa.Column("tenant_id", sa.Uuid()))
    for table in RESOURCES:
        # Existing tenant integrations stay tenant-managed. Do not infer a personal owner.
        managed = table in (*CONNECTIONS, "channel_configs")
        op.add_column(
            table,
            sa.Column(
                "tenant_owned",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true() if managed else sa.false(),
            ),
        )
        if managed:
            op.alter_column(table, "tenant_owned", server_default=sa.false())
            # Historical channels are not added to the public directory.
            op.add_column(
                table,
                sa.Column(
                    "visibility",
                    sa.String(16),
                    nullable=False,
                    server_default="legacy" if table == "channel_configs" else "tenant",
                ),
            )
            op.alter_column(table, "visibility", server_default="private")
        if table in CONNECTIONS:
            op.add_column(table, sa.Column("created_by", sa.Uuid()))


def downgrade() -> None:
    # Old binaries would treat private connections as shared. Refuse a lossy downgrade.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM tenant_memberships WHERE role = 'admin')
             OR EXISTS (SELECT 1 FROM mcp_servers WHERE NOT tenant_owned)
             OR EXISTS (SELECT 1 FROM remote_tools WHERE NOT tenant_owned)
             OR EXISTS (SELECT 1 FROM channel_configs WHERE visibility <> 'legacy')
             OR EXISTS (SELECT 1 FROM skills WHERE tenant_id IS NOT NULL)
             OR EXISTS (SELECT 1 FROM tenants WHERE monthly_token_limit IS NOT NULL OR active_job_limit IS NOT NULL)
             OR EXISTS (SELECT 1 FROM agents WHERE tenant_owned)
             OR EXISTS (SELECT 1 FROM knowledge_bases WHERE tenant_owned)
             OR EXISTS (SELECT 1 FROM graph_knowledge_bases WHERE tenant_owned)
             OR EXISTS (SELECT 1 FROM users WHERE role = 'admin')
          THEN RAISE EXCEPTION '请先核对租户授权、资源归属和配额，禁止无损性未知的权限降级';
          END IF;
        END $$;
    """)
    for table in RESOURCES:
        if table in CONNECTIONS:
            op.drop_column(table, "created_by")
        if table in (*CONNECTIONS, "channel_configs"):
            op.drop_column(table, "visibility")
        op.drop_column(table, "tenant_owned")
    op.drop_column("skills", "tenant_id")
    op.drop_column("tenants", "active_job_limit")
    op.drop_column("tenants", "monthly_token_limit")
    op.drop_constraint("ck_membership_role", "tenant_memberships", type_="check")
    op.drop_column("tenant_memberships", "role")
