"""A user can have independent daily summaries in multiple tenants."""

import sqlalchemy as sa

from alembic import op

revision = "b3bf9947d510"
down_revision = "91692c7242bd"
branch_labels = None
depends_on = None


def _replace_indexes(prefix: list[str]) -> None:
    for scope, columns, predicate in (
        ("shared", ["user_id", "date"], "agent_id IS NULL"),
        ("agent", ["user_id", "agent_id", "date"], "agent_id IS NOT NULL"),
    ):
        name = f"uq_daily_memories_{scope}_date"
        op.drop_index(name, table_name="daily_memories")
        op.create_index(
            name,
            "daily_memories",
            prefix + columns,
            unique=True,
            postgresql_where=sa.text(predicate),
        )


def upgrade() -> None:
    _replace_indexes(["tenant_id"])


def downgrade() -> None:
    # Index creation fails atomically if two tenants already have summaries for the same day.
    _replace_indexes([])
