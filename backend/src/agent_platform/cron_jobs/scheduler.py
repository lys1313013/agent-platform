"""Scheduler — APScheduler wrapper for cron job execution."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_platform.cron_jobs.claims import (
    MISFIRE_GRACE_SECONDS,
    OccurrenceClaims,
    OccurrenceExecutor,
    scheduled_run_time,
)
from agent_platform.cron_jobs.service import CronJobService
from agent_platform.db.models import CronJob, CronJobRun

logger = structlog.get_logger()

JobExecutor = Callable[[CronJob, AsyncSession, UUID], Awaitable[None]]

# All cron expressions / naive run_at values are interpreted in Beijing time
# (UTC+8), so users write times directly without UTC conversion. The container
# may run in UTC, so the timezone is pinned here rather than left to the host.
CRON_TIMEZONE = ZoneInfo("Asia/Shanghai")

# Module-level singleton so tool handlers / routes can notify the running
# scheduler when jobs are created/updated/deleted (otherwise changes only
# take effect after a full restart).
_global_scheduler: Scheduler | None = None


def set_global_scheduler(scheduler: Scheduler | None) -> None:
    global _global_scheduler
    _global_scheduler = scheduler


def get_global_scheduler() -> Scheduler | None:
    return _global_scheduler


class Scheduler:
    """Manages scheduled task execution via APScheduler."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        executor: JobExecutor | None = None,
    ):
        self._occurrence_executor = OccurrenceExecutor()
        self._scheduler = AsyncIOScheduler(
            timezone=CRON_TIMEZONE,
            executors={"default": self._occurrence_executor},
            job_defaults={"coalesce": True, "misfire_grace_time": MISFIRE_GRACE_SECONDS},
        )
        self._claims = OccurrenceClaims()
        self._session_factory = session_factory
        self._executor = executor

    def scheduled_count(self, job_ids: Sequence[UUID]) -> int:
        """Count active tenant jobs installed on this scheduler."""
        return sum(self._scheduler.get_job(str(job_id)) is not None for job_id in job_ids)

    def set_executor(self, executor: JobExecutor) -> None:
        self._executor = executor

    async def start(self) -> None:
        """Load active jobs from DB and schedule them."""
        async with self._session_factory() as db:
            jobs = await CronJobService.get_active_jobs(db)

        for job in jobs:
            self._schedule_job(job)

        self._scheduler.add_job(
            self._reconcile, "interval", seconds=10, id="system:reconcile-schedules",
            replace_existing=True, max_instances=1,
        )
        self._scheduler.start()
        logger.info("scheduler_started", job_count=len(jobs))

    async def _reconcile(self) -> None:
        """Recover schedule changes committed by any replica, including missed local updates."""
        async with self._session_factory() as db:
            jobs = await CronJobService.get_active_jobs(db)
        active = {str(job.id): job for job in jobs}
        for scheduled in self._scheduler.get_jobs():
            if scheduled.id.startswith("system:"):
                continue
            job = active.pop(scheduled.id, None)
            if job is None:
                self.remove_job(UUID(scheduled.id))
            elif scheduled.args[1] != job.schedule_version:
                self._schedule_job(job)
        for job in active.values():
            self._schedule_job(job)

    async def shutdown(self) -> None:
        tasks = self._occurrence_executor.pending_tasks()
        try:
            if self._scheduler.running:
                self._scheduler.shutdown(wait=False)
                # AsyncIOScheduler schedules its shutdown on the event loop.
                # Let it cancel jobs before waiting for their finally blocks.
                await asyncio.sleep(0)
        except BaseException:
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            raise
        finally:
            try:
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await self._claims.close()
        logger.info("scheduler_shutdown")

    def add_system_job(
        self,
        job_id: str,
        cron_expr: str,
        handler: Callable[[], Awaitable[None]],
    ) -> None:
        """Register a built-in platform job (not backed by a CronJob DB row)."""
        trigger = CronTrigger.from_crontab(cron_expr, timezone=CRON_TIMEZONE)

        async def execute_once() -> None:
            if await self._claims.claim(f"system:{job_id}", scheduled_run_time.get()):
                await handler()

        self._scheduler.add_job(
            execute_once,
            trigger=trigger,
            id=f"system:{job_id}",
            name=job_id,
            replace_existing=True,
        )
        logger.info("system_job_scheduled", job_id=job_id, cron=cron_expr)

    def add_job(self, job: CronJob) -> None:
        """Add a job to the scheduler (called after DB creation)."""
        self._schedule_job(job)

    def remove_job(self, job_id: UUID) -> None:
        """Remove a job from the scheduler (called after DB deletion)."""
        job_id_str = str(job_id)
        try:
            self._scheduler.remove_job(job_id_str)
        except Exception:
            pass

    def update_job(self, job: CronJob) -> None:
        """Update a job in the scheduler (remove old, add new)."""
        self.remove_job(job.id)
        if job.is_active:
            self._schedule_job(job)

    def _schedule_job(self, job: CronJob) -> None:
        """Add a single CronJob to APScheduler."""
        trigger = self._build_trigger(job)
        if trigger is None:
            logger.warning(
                "cron_job_no_trigger",
                job_id=str(job.id),
                name=job.name,
            )
            return

        self._scheduler.add_job(
            self._execute,
            trigger=trigger,
            args=[job.id, job.schedule_version],
            id=str(job.id),
            name=job.name,
            replace_existing=True,
        )
        logger.info(
            "cron_job_scheduled",
            job_id=str(job.id),
            name=job.name,
        )

    def _build_trigger(self, job: CronJob) -> CronTrigger | DateTrigger | None:
        if job.cron_expr:
            parts = job.cron_expr.strip().split()
            if len(parts) == 5:
                return CronTrigger(
                    minute=parts[0],
                    hour=parts[1],
                    day=parts[2],
                    month=parts[3],
                    day_of_week=parts[4],
                    timezone=CRON_TIMEZONE,
                )
        if job.run_at:
            return DateTrigger(run_date=job.run_at, timezone=CRON_TIMEZONE)
        return None

    async def _execute(self, job_id: UUID, schedule_version: UUID) -> None:
        """Execute a cron job — called by APScheduler when triggered."""
        async with self._session_factory() as db:
            job = await self._load_job(db, job_id, lock=True)
            if job is None:
                logger.warning("cron_job_not_found", job_id=str(job_id))
                return

            if not job.is_active or job.schedule_version != schedule_version:
                return

            if not await self._claims.claim(str(job_id), scheduled_run_time.get()):
                return

            # For one-shot jobs, deactivate after execution
            if job.run_at and not job.cron_expr:
                job.is_active = False
                self.remove_job(job_id)

            await self._execute_job(db, job)

    async def run_now(self, job_id: UUID) -> None:
        """Manually trigger a single execution of a cron job.

        Reuses the exact same execution pipeline as the scheduler trigger, so
        run records / output / errors are identical. Unlike the scheduler path
        it does not require the job to be active (a paused job can be run once
        on demand), and it does not deactivate one-shot jobs — those should
        still fire at their scheduled time.
        """
        async with self._session_factory() as db:
            job = await self._load_job(db, job_id)
            if job is None:
                raise ValueError(f"定时任务不存在: {job_id}")
            if job.is_suspended:
                raise ValueError("该任务已由租户管理员暂停")
            await self._execute_job(db, job)

    @staticmethod
    async def _load_job(db: AsyncSession, job_id: UUID, *, lock: bool = False) -> CronJob | None:
        query = select(CronJob).where(CronJob.id == job_id)
        if lock:
            query = query.with_for_update()
        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def _execute_job(self, db: AsyncSession, job: CronJob) -> None:
        """Core execution pipeline shared by the scheduler trigger and manual runs.

        Assumes the job is already loaded. Creates the execution log record and
        invokes the registered executor, finalizing the run on failure/timeout.
        """
        job_id = job.id

        # Set RLS context so future-enforced row policies see this job's owner
        await db.execute(
            select(func.set_config("app.current_user_id", str(job.user_id), True))
        )

        # Mark last_run_at
        await CronJobService.mark_run(db, job_id)

        # Create execution log record
        run = CronJobRun(
            job_id=job.id,
            tenant_id=job.tenant_id,
            user_id=job.user_id,
            status="running",
            delivery_status="pending" if job.channel_id else "not_requested",
            started_at=datetime.now(UTC),
        )
        db.add(run)
        await db.flush()
        run_id = run.id

        await db.commit()

        # Execute via registered executor
        if self._executor:
            try:
                await self._executor(job, db, run_id)
            except Exception as exc:
                logger.exception(
                    "cron_job_execution_failed",
                    job_id=str(job_id),
                    name=job.name,
                    error=str(exc),
                )
                # Fallback: executor raised before it could finalize the run record
                run.status = "failed"
                if run.delivery_status == "pending":
                    run.delivery_status = "not_requested"
                    run.delivery_reason = "execution_failed"
                run.error = str(exc) or "scheduler execution raised unexpectedly"
                run.finished_at = datetime.now(UTC)
                if run.started_at:
                    run.duration_ms = int(
                        (run.finished_at - run.started_at).total_seconds() * 1000
                    )
                await db.commit()
            else:
                # Safety net: executor returned without finalizing the run —
                # never leave a run stuck in "running" forever.
                if run.status == "running":
                    run.status = "failed"
                    if run.delivery_status == "pending":
                        run.delivery_status = "not_requested"
                        run.delivery_reason = "execution_failed"
                    run.error = "executor returned without finalizing the run"
                    run.finished_at = datetime.now(UTC)
                    if run.started_at:
                        run.duration_ms = int(
                            (run.finished_at - run.started_at).total_seconds() * 1000
                        )
                    await db.commit()
        else:
            logger.info(
                "cron_job_fired_no_executor",
                job_id=str(job_id),
                name=job.name,
            )
