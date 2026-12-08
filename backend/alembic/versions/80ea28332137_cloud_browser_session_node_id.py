"""Record the browser node responsible for each new cloud browser session."""

import sqlalchemy as sa

from alembic import op

revision = "80ea28332137"
down_revision = "a9c62b84d701"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cloud_browser_sessions", sa.Column("node_id", sa.Uuid(), nullable=True))
    # Old active rows have no trustworthy node attribution. Drain them on
    # the running version before switching to node-scoped maintenance.
    op.execute("SET LOCAL row_security = off")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM cloud_browser_sessions WHERE status <> 'closed') THEN
                RAISE EXCEPTION '请先在旧版关闭活动的云端浏览器会话，再升级节点归属字段';
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.drop_column("cloud_browser_sessions", "node_id")
