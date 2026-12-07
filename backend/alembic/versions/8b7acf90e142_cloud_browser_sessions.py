"""Persist cloud browser reservations, run grants, commands and handoffs."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "8b7acf90e142"
down_revision = "7f84f16ab2c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Older metadata-bootstrap databases can already contain these tables.
    op.create_table(
        "cloud_browser_sessions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("chat_session_id", sa.UUID(), nullable=False),
        sa.Column("request_id", sa.UUID(), nullable=False),
        sa.Column("request_digest", sa.String(length=64), nullable=False),
        sa.Column("current_origin", sa.String(length=512), nullable=True),
        sa.Column("profile_snapshot_status", sa.String(length=40), nullable=True),
        sa.Column("origins", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("profile_id", sa.UUID(), nullable=True),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("handoff_id", sa.UUID(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("control", sa.String(length=24), nullable=False),
        sa.Column("control_epoch", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=40), nullable=True),
        sa.Column("bound_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "tenant_id",
            "chat_session_id",
            "request_id",
            name="uq_cloud_browser_reservation",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "ix_cloud_browser_chat_history",
        "cloud_browser_sessions",
        ["chat_session_id", "user_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_cloud_browser_sessions_run_id"),
        "cloud_browser_sessions",
        ["run_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_cloud_browser_sessions_user_id"),
        "cloud_browser_sessions",
        ["user_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "uq_cloud_browser_active_chat",
        "cloud_browser_sessions",
        ["chat_session_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'closed'"),
        if_not_exists=True,
    )
    op.create_index(
        "uq_cloud_browser_active_profile",
        "cloud_browser_sessions",
        ["profile_id"],
        unique=True,
        postgresql_where=sa.text("profile_id IS NOT NULL AND status <> 'closed'"),
        if_not_exists=True,
    )
    op.create_table(
        "cloud_browser_run_grants",
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("run_id"),
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_cloud_browser_run_grants_session_id"),
        "cloud_browser_run_grants",
        ["session_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_table(
        "cloud_browser_commands",
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("session_id", "request_id"),
        if_not_exists=True,
    )
    op.create_table(
        "cloud_browser_handoffs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("source_run_id", sa.UUID(), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=40), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requires_review", sa.Boolean(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("continuation_run_id", sa.UUID(), nullable=True),
        sa.Column("start_state", sa.String(length=24), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_cloud_browser_handoffs_session_id"),
        "cloud_browser_handoffs",
        ["session_id"],
        unique=False,
        if_not_exists=True,
    )

    op.create_table(
        "cloud_browser_profiles",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16), server_default="active", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        if_not_exists=True,
    )
    op.create_index(
        "ix_cloud_browser_profiles_owner",
        "cloud_browser_profiles",
        ["tenant_id", "user_id"],
        if_not_exists=True,
    )
    for table in (
        "cloud_browser_profiles",
        "cloud_browser_sessions",
        "cloud_browser_run_grants",
        "cloud_browser_commands",
        "cloud_browser_handoffs",
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS user_isolation ON {table}")
        op.execute(
            f"CREATE POLICY user_isolation ON {table} "
            "USING (user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid) "
            "WITH CHECK (user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid)"
        )


def downgrade() -> None:
    op.drop_table("cloud_browser_profiles")
    op.drop_table("cloud_browser_handoffs")
    op.drop_table("cloud_browser_commands")
    op.drop_table("cloud_browser_run_grants")
    op.drop_table("cloud_browser_sessions")
