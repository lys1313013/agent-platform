"""Index pinned session pages and the owner's chronological job history."""

from alembic import op

revision = "c6a7a84e2f31"
down_revision = "be93fe09d11a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All ordering keys are descending, so PostgreSQL can scan backward.
    # Legacy sessions may still derive their tenant from their bound agent.
    op.create_index(
        "idx_sessions_user_source_pinned", "sessions",
        ["user_id", "source", "is_pinned", "updated_at", "id"], if_not_exists=True,
    )
    op.create_index(
        "idx_cron_runs_owner_started", "cron_job_runs",
        ["tenant_id", "user_id", "started_at", "id"], if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("idx_cron_runs_owner_started", table_name="cron_job_runs")
    op.drop_index("idx_sessions_user_source_pinned", table_name="sessions")
