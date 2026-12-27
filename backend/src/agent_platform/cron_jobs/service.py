"""CronJobService — CRUD for scheduled tasks."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import structlog
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.permissions import audit
from agent_platform.channels.access import notification_binding
from agent_platform.core.execution_scope import (
    ExecutionAccessError,
    require_agent_tenant,
    require_execution_user,
)
from agent_platform.cron_jobs.expressions import normalize_cron
from agent_platform.db.models import CronJob, LLMModel, Tenant, TenantMembership, User
from agent_platform.llm.catalog import available_models_query

logger = structlog.get_logger()


class CronJobConflict(ValueError):
    pass


async def validate_job_scope(db, tenant_id, user_id, agent_id, channel_id, binding_id=None) -> UUID | None:
    await require_execution_user(db, user_id, tenant_id)
    if agent_id is not None and await require_agent_tenant(db, user_id, agent_id) != tenant_id:
        raise ExecutionAccessError("智能体与任务所属租户不一致")
    if channel_id is None:
        if binding_id is not None:
            raise ExecutionAccessError("选择收件账号时必须指定通知渠道")
        return None
    return (await notification_binding(db, tenant_id, user_id, channel_id, binding_id, lock=True)).id


async def check_schedule_quota(db: AsyncSession, tenant_id: UUID) -> None:
    limit = await db.scalar(select(Tenant.active_job_limit).where(Tenant.id == tenant_id).with_for_update())
    if limit is not None:
        active = await db.scalar(select(func.count(CronJob.id)).where(
            CronJob.tenant_id == tenant_id, CronJob.is_active))
        if active >= limit:
            raise CronJobConflict("当前租户已达到启用任务数量上限")


async def validate_job_model(db: AsyncSession, tenant_id: UUID, model_id: UUID) -> None:
    """An explicit override must remain usable in the job's tenant; never fall back."""
    model = await db.scalar(
        available_models_query(tenant_id).with_only_columns(LLMModel.id).where(LLMModel.id == model_id)
    )
    if model is None:
        raise ValueError("指定的执行模型不存在、已停用或不属于任务租户")


class CronJobService:
    """Stateless service for managing scheduled tasks."""

    @staticmethod
    def jobs_query(tenant_id: UUID, *, actor_user_id: UUID):
        """Owner-scoped rows for a tenant already authorized by the caller."""
        return (
            select(CronJob)
            .where(CronJob.tenant_id == tenant_id, CronJob.user_id == actor_user_id)
            .order_by(CronJob.last_run_at.desc().nulls_last(), CronJob.id.desc())
        )

    @staticmethod
    async def list_jobs(
        db: AsyncSession,
        tenant_id: UUID,
        limit: int = 50,
        offset: int = 0,
        *,
        actor_user_id: UUID,
    ) -> list[CronJob]:
        await require_execution_user(db, actor_user_id, tenant_id)
        stmt = CronJobService.jobs_query(tenant_id, actor_user_id=actor_user_id)
        result = await db.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    @staticmethod
    async def get_job(
        db: AsyncSession,
        job_id: UUID,
        tenant_id: UUID | None,
        *,
        actor_user_id: UUID,
        lock: bool = False,
    ) -> CronJob | None:
        query = select(CronJob).where(CronJob.id == job_id, CronJob.user_id == actor_user_id)
        if tenant_id is not None:
            query = query.where(CronJob.tenant_id == tenant_id)
        if lock:
            query = query.with_for_update()
        result = await db.execute(query)
        job = result.scalar_one_or_none()
        if job is not None:
            await require_execution_user(db, actor_user_id, job.tenant_id)
        return job

    @staticmethod
    async def create_job(
        db: AsyncSession,
        tenant_id: UUID | None,
        user_id: UUID,
        name: str,
        task_config: dict,
        agent_id: UUID | None = None,
        message: str | None = None,
        cron_expr: str | None = None,
        run_at: datetime | None = None,
        channel_id: UUID | None = None,
        is_active: bool = True,
        request_id: UUID | None = None,
        allow_duplicate: bool = False,
        model_id: UUID | None = None,
        channel_binding_id: UUID | None = None,
    ) -> CronJob:
        # 租户必须显式解析，禁止静默回退到默认租户（否则任务归错租户、管理页不可见）。
        tenant_id = await CronJobService._resolve_tenant(
            db, tenant_id, user_id, agent_id
        )
        recipient = await validate_job_scope(db, tenant_id, user_id, agent_id, channel_id, channel_binding_id)
        if model_id is not None:
            await validate_job_model(db, tenant_id, model_id)
        if cron_expr:
            cron_expr = normalize_cron(cron_expr)
        elif run_at is None:
            raise ValueError("必须配置 cron_expr 或 run_at")
        if run_at is not None and run_at.tzinfo is None:
            from agent_platform.cron_jobs.expressions import TIMEZONE
            run_at = run_at.replace(tzinfo=TIMEZONE)
        values = {"tenant_id": tenant_id, "user_id": user_id, "agent_id": agent_id, "name": name,
                  "message": message, "cron_expr": cron_expr, "run_at": run_at,
                  "task_config": task_config, "channel_id": channel_id, "is_active": is_active,
                  "model_id": model_id, "channel_binding_id": recipient}
        # Serialize submissions by owner, including concurrent retries with different names.
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": f"cron-create:{tenant_id}:{user_id}"})
        job_id = uuid5(NAMESPACE_URL, f"agent-platform-cron:{tenant_id}:{user_id}:{request_id}") if request_id else None
        if job_id is not None:
            existing = await db.get(CronJob, job_id)
            if existing is not None:
                if any(getattr(existing, k) != v for k, v in values.items()):
                    raise CronJobConflict("请求标识已用于不同配置，请重新打开创建窗口")
                return existing
        matches = (await db.scalars(select(CronJob).where(
            CronJob.tenant_id == tenant_id, CronJob.user_id == user_id,
            CronJob.name == name, CronJob.is_active == is_active,
        ))).all()
        for existing in matches:
            old_values = {k: getattr(existing, k) for k in values}
            if old_values["cron_expr"]:
                old_values["cron_expr"] = normalize_cron(old_values["cron_expr"], legacy=True)
            if old_values == values:
                if request_id is not None:
                    raise CronJobConflict(f"已存在相同任务 {existing.id}，请使用已有任务")
                return existing
        if matches and not allow_duplicate:
            raise CronJobConflict("已存在同名但配置不同的任务；请编辑已有任务，或确认需要并存")
        if is_active:
            await check_schedule_quota(db, tenant_id)
        job = CronJob(**values, **({"id": job_id} if job_id is not None else {}))
        db.add(job)
        await db.flush()
        await db.refresh(job)
        audit(db, user_id, tenant_id, "cron.create", job.id, is_active=job.is_active)
        logger.info("cron_job_created", job_id=str(job.id), name=name)
        return job

    @staticmethod
    async def _resolve_tenant(
        db: AsyncSession,
        tenant_id: UUID | None,
        user_id: UUID,
        agent_id: UUID | None,
    ) -> UUID:
        """解析定时任务所属租户。

        优先级：显式传入 → 已授权智能体的租户。
        均解析不到时抛错（响亮失败），绝不回退到默认租户。
        """
        if tenant_id is not None:
            return tenant_id
        if agent_id is not None:
            return await require_agent_tenant(db, user_id, agent_id)
        raise ExecutionAccessError("创建任务必须明确执行租户或智能体，不能回退用户当前租户")

    @staticmethod
    async def update_job(
        db: AsyncSession,
        job_id: UUID,
        tenant_id: UUID | None,
        name: str | None = None,
        agent_id: UUID | None = None,
        message: str | None = None,
        cron_expr: str | None = None,
        run_at: datetime | None = None,
        task_config: dict | None = None,
        channel_id: UUID | None = None,
        is_active: bool | None = None,
        clear_channel: bool = False,
        model_id: UUID | None = None,
        clear_model: bool = False,
        channel_binding_id: UUID | None = None,
        *,
        actor_user_id: UUID,
    ) -> CronJob | None:
        job = await CronJobService.get_job(db, job_id, tenant_id, actor_user_id=actor_user_id, lock=True)
        if not job:
            return None

        target_channel = None if clear_channel else (channel_id or job.channel_id)
        recipient = channel_binding_id
        if not clear_channel and target_channel == job.channel_id and recipient is None:
            recipient = job.channel_binding_id
        # Pausing must remain possible even if a notification binding was revoked.
        pause_only = is_active is False and not any((agent_id, channel_id, recipient != job.channel_binding_id,
            name, message, cron_expr, run_at, task_config, model_id, clear_model, clear_channel))
        if not pause_only:
            job.channel_binding_id = await validate_job_scope(
                db, job.tenant_id, job.user_id, agent_id or job.agent_id, target_channel, recipient)
        if is_active and job.is_suspended:
            raise CronJobConflict("该任务已由租户管理员暂停")
        if is_active and not job.is_active:
            await check_schedule_quota(db, job.tenant_id)
        if model_id is not None and not clear_model:
            await validate_job_model(db, job.tenant_id, model_id)
        if cron_expr is not None:
            # A legacy unchanged string is not reinterpreted on unrelated edits.
            cron_expr = normalize_cron(cron_expr, legacy=cron_expr == job.cron_expr) if cron_expr else cron_expr
        if ((cron_expr is not None and cron_expr != job.cron_expr)
                or (run_at is not None and run_at != job.run_at)
                or (is_active is not None and is_active != job.is_active)):
            job.schedule_version = uuid4()
        if name is not None:
            job.name = name
        if agent_id is not None:
            job.agent_id = agent_id
        if message is not None:
            job.message = message
        if cron_expr is not None:
            job.cron_expr = cron_expr
        if run_at is not None:
            job.run_at = run_at
        if task_config is not None:
            job.task_config = task_config
        if clear_model:
            job.model_id = None
        elif model_id is not None:
            job.model_id = model_id
        if clear_channel:
            job.channel_id = None
        elif channel_id is not None:
            job.channel_id = channel_id
        if is_active is not None:
            job.is_active = is_active

        await db.flush()
        await db.refresh(job)
        audit(db, actor_user_id, job.tenant_id, "cron.update", job.id, is_active=job.is_active)
        logger.info("cron_job_updated", job_id=str(job.id))
        return job

    @staticmethod
    async def delete_job(
        db: AsyncSession,
        job_id: UUID,
        tenant_id: UUID | None,
        *,
        actor_user_id: UUID,
    ) -> bool:
        job = await CronJobService.get_job(db, job_id, tenant_id, actor_user_id=actor_user_id, lock=True)
        if not job:
            return False
        audit(db, actor_user_id, job.tenant_id, "cron.delete", job.id)
        await db.delete(job)
        await db.flush()
        logger.info("cron_job_deleted", job_id=str(job.id))
        return True

    @staticmethod
    async def mark_run(
        db: AsyncSession,
        job_id: UUID,
    ) -> None:
        """Update last_run_at to now for a given job."""
        result = await db.execute(select(CronJob).where(CronJob.id == job_id))
        job = result.scalar_one_or_none()
        if job:
            job.last_run_at = datetime.now(UTC)
            await db.flush()

    @staticmethod
    async def get_active_jobs(
        db: AsyncSession,
    ) -> list[CronJob]:
        """Get all active jobs across all users (for scheduler)."""
        result = await db.execute(
            select(CronJob).join(Tenant, Tenant.id == CronJob.tenant_id)
            .join(User, User.id == CronJob.user_id)
            .join(TenantMembership, (TenantMembership.tenant_id == Tenant.id)
                  & (TenantMembership.user_id == User.id))
            .where(CronJob.is_active, User.is_active, Tenant.is_active)
        )
        return list(result.scalars().all())
