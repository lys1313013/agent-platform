"""Usage analytics routes: /api/analytics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.auth.permissions import require_tenant_admin, visible_filter
from agent_platform.core.metering import today_utc
from agent_platform.core.session_access import in_session_tenant
from agent_platform.db.connection import get_db
from agent_platform.db.models import Agent, Message, Session, TenantUsageDaily, User

router = APIRouter(prefix="/api/analytics", tags=["analytics"])

Scope = Literal["mine", "tenant", "global"]


# ---- Schemas ----


class SummaryOut(BaseModel):
    sessions: int
    messages: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    request_count: int
    active_users: int | None = None
    prev_sessions: int
    prev_messages: int
    prev_total_tokens: int
    prev_request_count: int


class TrendPoint(BaseModel):
    date: date
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    sessions: int


class DistributionItem(BaseModel):
    key: str
    label: str
    sessions: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    request_count: int = 0


class DetailItem(BaseModel):
    date: date
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    request_count: int


class DetailPage(BaseModel):
    items: list[DetailItem]
    total: int


# ---- Helpers ----


def _resolve_range(start: date | None, end: date | None) -> tuple[date, date]:
    today = today_utc()
    first, last = start or today, end or today
    if last < first or (last - first).days > 366:
        raise HTTPException(422, "统计区间应在 366 天以内")
    return first, last


@dataclass(frozen=True)
class UsageAccess:
    user_id: UUID | None
    tenant_id: UUID | None


async def _check_scope(scope: Scope, user: User, db: AsyncSession) -> UsageAccess:
    if scope == "global":
        if user.role != "superadmin":
            raise HTTPException(403, "需要平台超级管理员权限")
        return UsageAccess(None, None)
    if scope == "tenant":
        await require_tenant_admin(db, user.id, user.tenant_id)
        return UsageAccess(None, user.tenant_id)
    return UsageAccess(user.id, user.tenant_id)


def _usage_filter(access: UsageAccess, start: date, end: date):
    conds = [TenantUsageDaily.date.between(start, end)]
    if access.tenant_id is not None:
        conds.append(TenantUsageDaily.tenant_id == access.tenant_id)
    if access.user_id is not None:
        conds.append(TenantUsageDaily.user_id == access.user_id)
    return conds


def _session_filter(access: UsageAccess, start: date, end: date):
    conds = [func.date(Session.created_at).between(start, end)]
    if access.tenant_id is not None:
        conds.append(in_session_tenant(access.tenant_id))
    if access.user_id is not None:
        conds.append(Session.user_id == access.user_id)
    return conds


def _message_filter(access: UsageAccess, start: date, end: date):
    conds = [func.date(Message.created_at).between(start, end)]
    if access.tenant_id is not None:
        conds.append(Message.session_id.in_(select(Session.id).where(in_session_tenant(access.tenant_id))))
    if access.user_id is not None:
        conds.append(Message.user_id == access.user_id)
    return conds


async def _sum_usage(db: AsyncSession, access: UsageAccess, start: date, end: date):
    row = (
        await db.execute(
            select(
                func.coalesce(func.sum(TenantUsageDaily.prompt_tokens), 0),
                func.coalesce(func.sum(TenantUsageDaily.completion_tokens), 0),
                func.coalesce(func.sum(TenantUsageDaily.total_tokens), 0),
                func.coalesce(func.sum(TenantUsageDaily.request_count), 0),
            ).where(*_usage_filter(access, start, end))
        )
    ).one()
    return int(row[0]), int(row[1]), int(row[2]), int(row[3])


# ---- Routes ----


@router.get("/summary", response_model=SummaryOut)
async def get_summary(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    scope: Scope = Query(default="mine"),
) -> SummaryOut:
    access = await _check_scope(scope, user, db)
    start, end = _resolve_range(start, end)
    days = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)

    prompt, completion, total, requests = await _sum_usage(db, access, start, end)
    _, _, prev_total, prev_requests = await _sum_usage(db, access, prev_start, prev_end)

    sessions = await db.scalar(
        select(func.count(Session.id)).where(*_session_filter(access, start, end))
    )
    prev_sessions = await db.scalar(
        select(func.count(Session.id)).where(*_session_filter(access, prev_start, prev_end))
    )
    messages = await db.scalar(
        select(func.count(Message.id)).where(*_message_filter(access, start, end))
    )
    prev_messages = await db.scalar(
        select(func.count(Message.id)).where(*_message_filter(access, prev_start, prev_end))
    )

    active_users = None
    if access.user_id is None:
        active_users = await db.scalar(
            select(func.count(func.distinct(Session.user_id))).where(
                *_session_filter(access, start, end)
            )
        )

    return SummaryOut(
        sessions=sessions or 0,
        messages=messages or 0,
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        request_count=requests,
        active_users=active_users,
        prev_sessions=prev_sessions or 0,
        prev_messages=prev_messages or 0,
        prev_total_tokens=prev_total,
        prev_request_count=prev_requests,
    )


@router.get("/trend", response_model=list[TrendPoint])
async def get_trend(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    scope: Scope = Query(default="mine"),
) -> list[TrendPoint]:
    access = await _check_scope(scope, user, db)
    start, end = _resolve_range(start, end)

    usage_rows = (
        await db.execute(
            select(
                TenantUsageDaily.date,
                func.coalesce(func.sum(TenantUsageDaily.prompt_tokens), 0),
                func.coalesce(func.sum(TenantUsageDaily.completion_tokens), 0),
                func.coalesce(func.sum(TenantUsageDaily.total_tokens), 0),
            )
            .where(*_usage_filter(access, start, end))
            .group_by(TenantUsageDaily.date)
        )
    ).all()
    usage_by_date = {r[0]: r for r in usage_rows}

    session_rows = (
        await db.execute(
            select(func.date(Session.created_at), func.count(Session.id))
            .where(*_session_filter(access, start, end))
            .group_by(func.date(Session.created_at))
        )
    ).all()
    sessions_by_date = {r[0]: int(r[1]) for r in session_rows}

    points: list[TrendPoint] = []
    day = start
    while day <= end:
        u = usage_by_date.get(day)
        points.append(
            TrendPoint(
                date=day,
                prompt_tokens=int(u[1]) if u else 0,
                completion_tokens=int(u[2]) if u else 0,
                total_tokens=int(u[3]) if u else 0,
                sessions=sessions_by_date.get(day, 0),
            )
        )
        day += timedelta(days=1)
    return points


@router.get("/distribution", response_model=list[DistributionItem])
async def get_distribution(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    by: Literal["model", "agent", "user"] = Query(default="model"),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    scope: Scope = Query(default="mine"),
) -> list[DistributionItem]:
    access = await _check_scope(scope, user, db)
    start, end = _resolve_range(start, end)

    if by == "model":
        rows = (
            await db.execute(
                select(
                    TenantUsageDaily.model,
                    func.sum(TenantUsageDaily.prompt_tokens),
                    func.sum(TenantUsageDaily.completion_tokens),
                    func.sum(TenantUsageDaily.total_tokens),
                    func.sum(TenantUsageDaily.request_count),
                )
                .where(*_usage_filter(access, start, end))
                .group_by(TenantUsageDaily.model)
                .order_by(func.sum(TenantUsageDaily.total_tokens).desc())
            )
        ).all()
        return [
            DistributionItem(
                key=r[0],
                label=r[0],
                prompt_tokens=int(r[1] or 0),
                completion_tokens=int(r[2] or 0),
                total_tokens=int(r[3] or 0),
                request_count=int(r[4] or 0),
            )
            for r in rows
        ]

    if by == "agent":
        rows = (
            await db.execute(
                select(Session.agent_id, func.count(Session.id))
                .where(*_session_filter(access, start, end))
                .group_by(Session.agent_id)
                .order_by(func.count(Session.id).desc())
            )
        ).all()
        agent_ids = [r[0] for r in rows if r[0] is not None]
        names: dict[UUID, str] = {}
        if agent_ids and access.tenant_id is not None:
            name_rows = (
                await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids), visible_filter(Agent, user.id, access.tenant_id)))
            ).all()
            names = {r[0]: r[1] for r in name_rows}
        return [
            DistributionItem(
                key=str(r[0]) if r[0] else "none",
                label=names.get(r[0], "智能体 " + str(r[0])[:8]) if r[0] else "未绑定智能体",
                sessions=int(r[1]),
            )
            for r in rows
        ]

    # Only an explicit aggregate view may compare users.
    if access.user_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="需要租户或平台统计权限",
        )
    rows = (
        await db.execute(
            select(
                TenantUsageDaily.user_id,
                func.sum(TenantUsageDaily.prompt_tokens),
                func.sum(TenantUsageDaily.completion_tokens),
                func.sum(TenantUsageDaily.total_tokens),
                func.sum(TenantUsageDaily.request_count),
            )
            .where(*_usage_filter(access, start, end))
            .group_by(TenantUsageDaily.user_id)
            .order_by(func.sum(TenantUsageDaily.total_tokens).desc())
            .limit(20)
        )
    ).all()
    user_ids = [r[0] for r in rows]
    usernames: dict[UUID, str] = {}
    if user_ids:
        name_rows = (
            await db.execute(select(User.id, User.username).where(User.id.in_(user_ids)))
        ).all()
        usernames = {r[0]: r[1] for r in name_rows}
    return [
        DistributionItem(
            key=str(r[0]),
            label=usernames.get(r[0], str(r[0])[:8]) if r[0] else "系统任务",
            prompt_tokens=int(r[1] or 0),
            completion_tokens=int(r[2] or 0),
            total_tokens=int(r[3] or 0),
            request_count=int(r[4] or 0),
        )
        for r in rows
    ]


@router.get("/detail", response_model=DetailPage)
async def get_detail(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    scope: Scope = Query(default="mine"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> DetailPage:
    access = await _check_scope(scope, user, db)
    start, end = _resolve_range(start, end)

    conds = _usage_filter(access, start, end)
    usage = TenantUsageDaily
    groups = select(
        usage.date, usage.model,
        func.sum(usage.prompt_tokens).label("prompt_tokens"),
        func.sum(usage.completion_tokens).label("completion_tokens"),
        func.sum(usage.total_tokens).label("total_tokens"),
        func.sum(usage.request_count).label("request_count"),
    ).where(*conds).group_by(usage.date, usage.model)
    total = await db.scalar(select(func.count()).select_from(groups.subquery()))
    rows = (await db.execute(
        groups.order_by(usage.date.desc(), usage.model).offset((page - 1) * page_size).limit(page_size)
    )).all()

    return DetailPage(
        items=[
            DetailItem(
                date=r.date if isinstance(r.date, date) else r.date.date(),
                model=r.model,
                prompt_tokens=r.prompt_tokens,
                completion_tokens=r.completion_tokens,
                total_tokens=r.total_tokens,
                request_count=r.request_count,
            )
            for r in rows
        ],
        total=total or 0,
    )
