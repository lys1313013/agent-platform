"""Pin delivery to a specific channel binding. Never guess historical recipients."""

import sqlalchemy as sa

from alembic import op

revision = "5a91b92d0203"
down_revision = "2b570f64ec01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cron_jobs", sa.Column("channel_binding_id", sa.Uuid()))


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM cron_jobs WHERE channel_binding_id IS NOT NULL)
          THEN RAISE EXCEPTION '不能丢弃定时任务的指定收件人';
          END IF;
        END $$;
    """)
    op.drop_column("cron_jobs", "channel_binding_id")
