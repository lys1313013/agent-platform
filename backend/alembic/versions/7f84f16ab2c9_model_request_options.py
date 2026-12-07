"""Add model-level service tier and extra request parameters."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "7f84f16ab2c9"
down_revision = "f17bcf24e610"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "llm_models",
        sa.Column("service_tier", sa.String(32), comment="上游请求服务档位"),
        if_not_exists=True,
    )
    op.add_column(
        "llm_models",
        sa.Column("extra_request_params", postgresql.JSONB(), comment="上游请求体额外参数"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_column("llm_models", "extra_request_params")
    op.drop_column("llm_models", "service_tier")
