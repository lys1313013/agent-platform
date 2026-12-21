"""Tenant accounting for the model boundary, including utility models and streams."""

from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import wraps
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.db.connection import get_session_factory
from agent_platform.db.models import Tenant, TenantUsageDaily


class QuotaExceededError(ValueError):
    """The usage already reported by the provider has reached the tenant limit."""


def today_utc() -> date:
    return datetime.now(UTC).date()


async def monthly_usage(db: AsyncSession, tenant_id: UUID) -> int:
    today = today_utc()
    return int(
        await db.scalar(
            select(func.sum(TenantUsageDaily.total_tokens)).where(
                TenantUsageDaily.tenant_id == tenant_id,
                TenantUsageDaily.date.between(today.replace(day=1), today),
            )
        )
        or 0
    )


@dataclass(frozen=True)
class ModelCharge:
    tenant_id: UUID
    user_id: UUID | None
    model: str
    day: date

    async def record(self, usage: dict | None) -> None:
        if not usage:
            return
        prompt = max(0, int(usage.get("prompt_tokens") or 0))
        completion = max(0, int(usage.get("completion_tokens") or 0))
        total = max(0, int(usage.get("total_tokens") or 0)) or prompt + completion
        table = TenantUsageDaily
        stmt = insert(table).values(
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            date=self.day,
            model=self.model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            request_count=1,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_tenant_usage_day",
            set_={
                key: getattr(table, key) + getattr(stmt.excluded, key)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "request_count")
            },
        )
        async with get_session_factory()() as db:
            await db.execute(stmt)
            await db.commit()


async def before_request(provider) -> ModelCharge | None:
    tenant_id = getattr(provider, "billing_tenant_id", None)
    if tenant_id is None:
        # A raw SDK client outside the tenant model factory has no business account.
        return None
    from agent_platform.core.execution_scope import (
        execution_tenant_id,
        execution_user_id,
        require_execution_user,
    )

    scope = execution_tenant_id()
    actor = execution_user_id()
    configured_actor = getattr(provider, "billing_user_id", None)
    if scope is not None and scope != tenant_id:
        raise ValueError("模型与执行租户不一致")
    if actor and configured_actor and actor != configured_actor:
        raise ValueError("模型与执行用户不一致")
    actor = actor or configured_actor
    async with get_session_factory()() as db:
        if actor is not None:
            await require_execution_user(db, actor, tenant_id)
        tenant = await db.scalar(select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active))
        if tenant is None:
            raise ValueError("模型所属租户不可用")
        limit = tenant.monthly_token_limit
        if limit is not None and await monthly_usage(db, tenant_id) >= limit:
            raise QuotaExceededError("本租户本月模型用量已达上限，请联系租户管理员")
    return ModelCharge(tenant_id, actor, provider.model, today_utc())


def meter_complete(method):
    @wraps(method)
    async def complete(self, *args, **kwargs):
        charge = await before_request(self)
        result = await method(self, *args, **kwargs)
        if charge is not None:
            await charge.record(result.usage)
        return result

    return complete


def meter_stream(method):
    @wraps(method)
    async def stream(self, *args, **kwargs):
        charge = await before_request(self)
        usage = None
        try:
            async with aclosing(method(self, *args, **kwargs)) as events:
                async for event in events:
                    if charge is not None and event.usage:
                        usage = event.usage
                    yield event
        finally:
            if charge is not None and usage:
                await charge.record(usage)

    return stream
