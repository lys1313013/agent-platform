"""Attribute new sessions and token charges without guessing historical tenants."""

import sqlalchemy as sa

from alembic import op

revision = "87e356f21acd"
down_revision = "720e1f5fc111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("tenant_id", sa.Uuid()))
    op.create_table(
        "tenant_usage_daily",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid()),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=False),
        sa.Column("total_tokens", sa.BigInteger(), nullable=False),
        sa.Column("request_count", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "date",
            "user_id",
            "model",
            name="uq_tenant_usage_day",
            postgresql_nulls_not_distinct=True,
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM tenant_usage_daily) OR EXISTS (SELECT 1 FROM sessions WHERE tenant_id IS NOT NULL)"
        )
    ):
        raise RuntimeError("Permission data requires explicit review before rollback")
    op.drop_table("tenant_usage_daily")
    op.drop_column("sessions", "tenant_id")
