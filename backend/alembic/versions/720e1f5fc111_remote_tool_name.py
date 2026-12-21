"""Keep the user-specified alias separate from the namespaced callable name."""

import sqlalchemy as sa

from alembic import op

revision = "720e1f5fc111"
down_revision = "6c01deab1034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("remote_tools", sa.Column("configured_name", sa.String(64)))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM remote_tools WHERE configured_name IS NOT NULL)")
    ):
        raise RuntimeError("Permission data requires explicit review before rollback")
    op.drop_column("remote_tools", "configured_name")
