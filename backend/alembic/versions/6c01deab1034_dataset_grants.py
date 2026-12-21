"""Issue single-use RAGFlow dataset authorizations without changing existing knowledge bases."""

import sqlalchemy as sa

from alembic import op

revision = "6c01deab1034"
down_revision = "5a91b92d0203"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dataset_grants",
        sa.Column("dataset_id", sa.String(256), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("granted_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM dataset_grants)")):
        raise RuntimeError("Permission data requires explicit review before rollback")
    op.drop_table("dataset_grants")
