"""Personal trace views and explicitly authorized tenant metrics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import and_, case, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser, DbSession
from agent_platform.auth.permissions import require_tenant_admin
from agent_platform.db.connection import get_db
from agent_platform.db.models import (
    Agent,
    AgentTraceLog,
    LLMCallLog,
    Session,
    Tenant,
    ToolCallLog,
    User,
)

router = APIRouter(prefix="/api/observability", tags=["observability"])


@dataclass(frozen=True)
class ObservationScope:
    id: UUID
    tenant_id: UUID
    tenant_wide: bool


async def observation_scope(
    user: CurrentUser, db: DbSession, scope: Literal["mine", "tenant"] = "mine",
) -> ObservationScope:
    if scope == "tenant":
        await require_tenant_admin(db, user.id, user.tenant_id)
    return ObservationScope(user.id, user.tenant_id, scope == "tenant")


Observer = Annotated[ObservationScope, Depends(observation_scope)]


def _scope(user: ObservationScope, model) -> list:
    filters = [model.tenant_id == user.tenant_id]
    if not user.tenant_wide:
        filters.append(model.user_id == user.id)
    return filters


# ---- Time helpers ----


def _resolve_range(
    window: str = "24h",
    start: datetime | None = None,
    end: datetime | None = None,
) -> tuple[datetime, datetime]:
    if (start is None) != (end is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="start and end must be provided together",
        )
    if start is not None and end is not None:
        start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
        end = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
        if start >= end:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="start must be earlier than end",
            )
        if end - start > timedelta(days=366):
            raise HTTPException(422, detail="Maximum observation range is 366 days")
        return start, end
    now = datetime.now(UTC)
    if window == "1h":
        return now - timedelta(hours=1), now
    if window == "7d":
        return now - timedelta(days=7), now
    return now - timedelta(hours=24), now


def _bucket_expr(column, window: str):
    trunc = "minute" if window == "1h" else "day" if window == "7d" else "hour"
    # 先转 UTC 墙钟再截断，保证 bucket 边界与 _fill_series 的 UTC 对齐一致
    return func.timezone("UTC", func.date_trunc(trunc, func.timezone("UTC", column)))


def _bucket_step(window: str) -> timedelta:
    if window == "1h":
        return timedelta(minutes=1)
    if window == "7d":
        return timedelta(days=1)
    return timedelta(hours=1)


def _series_bounds(start: datetime, end: datetime, step: timedelta) -> tuple[datetime, int]:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    first = (start - epoch) // step
    count = (end - epoch) // step - first + 1
    if count > 1441:
        raise HTTPException(422, detail="Maximum series length is 1441 points; choose a coarser granularity")
    return epoch + first * step, count


def _fill_series(
    start: datetime, end: datetime, step: timedelta, data: dict[datetime, float],
) -> list[dict]:
    first, count = _series_bounds(start, end, step)
    points = []
    for index in range(count):
        bucket = first + step * index
        points.append({"ts": bucket.isoformat(), "value": data.get(bucket, 0.0)})
    return points


# ---- Schemas ----


class OverviewCards(BaseModel):
    llm_requests: int
    tool_requests: int
    llm_error_rate: float
    tool_error_rate: float
    avg_ttft_ms: float | None
    p95_latency_ms: float | None
    total_tokens: int
    context_util_p95: float | None
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int
    cache_hit_rate: float


class OverviewOut(BaseModel):
    cards: OverviewCards
    series: dict[str, list[dict]]


class TraceItem(BaseModel):
    trace_id: UUID
    session_id: UUID | None
    agent_id: UUID | None
    status: str
    iteration_count: int
    tool_call_count: int
    total_tokens: int
    duration_ms: int | None
    created_at: datetime
    session_title: str | None = None
    agent_name: str | None = None


class TracePage(BaseModel):
    items: list[TraceItem]
    total: int


class DistributionItem(BaseModel):
    key: str
    label: str
    request_count: int = 0
    total_tokens: int = 0
    error_count: int = 0
    avg_duration_ms: float | None = None


class ToolRankItem(BaseModel):
    tool_name: str
    request_count: int
    error_count: int
    error_rate: float
    avg_duration_ms: float | None
    p95_duration_ms: float | None
    total_injected_tokens: int


class ToolTrendPoint(BaseModel):
    ts: str
    request_count: int
    error_count: int


class QualityOut(BaseModel):
    trace_count: int
    success_count: int
    error_count: int
    interrupted_count: int
    avg_duration_ms: float | None
    avg_tokens_per_trace: float | None
    avg_llm_calls: float | None
    avg_tool_calls: float | None
    compress_count: int
    saved_tokens: int
    daily: list[dict]


# ---- Overview ----


@router.get("/overview", response_model=OverviewOut)
async def get_overview(
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    window: str = Query(default="24h", pattern="^(1h|24h|7d)$"),
    start_at: datetime | None = Query(default=None, alias="start"),
    end_at: datetime | None = Query(default=None, alias="end"),
) -> OverviewOut:
    start, end = _resolve_range(window, start_at, end_at)

    def _in_range(col, model):
        return [col >= start, col <= end, *_scope(user, model)]

    step = _bucket_step(window)
    _series_bounds(start, end, step)
    llm_bucket = _bucket_expr(LLMCallLog.created_at, window)
    tool_bucket = _bucket_expr(ToolCallLog.created_at, window)
    # Each scan emits both its UTC buckets and the overall row (NULL bucket).
    llm_rows = (await db.execute(
        select(
            llm_bucket.label("bucket"), func.count().label("requests"),
            func.count().filter(LLMCallLog.final_status == "failed").label("failed"),
            func.avg(LLMCallLog.ttft_ms).label("ttft"),
            func.percentile_cont(0.95).within_group(LLMCallLog.duration_ms).label("latency"),
            func.percentile_cont(0.95).within_group(LLMCallLog.context_utilization).label("util"),
            func.coalesce(func.sum(LLMCallLog.total_tokens), 0).label("tokens"),
            func.coalesce(func.sum(LLMCallLog.prompt_tokens), 0).label("prompt"),
            func.coalesce(func.sum(LLMCallLog.completion_tokens), 0).label("completion"),
            func.coalesce(func.sum(LLMCallLog.cache_read_tokens), 0).label("cached"),
        ).where(*_in_range(LLMCallLog.created_at, LLMCallLog))
        .group_by(func.grouping_sets(tuple_(llm_bucket), tuple_()))
    )).all()
    tool_rows = (await db.execute(
        select(tool_bucket.label("bucket"), func.count().label("requests"),
               func.count().filter(ToolCallLog.is_error.is_(True)).label("failed"))
        .where(*_in_range(ToolCallLog.created_at, ToolCallLog))
        .group_by(func.grouping_sets(tuple_(tool_bucket), tuple_()))
    )).all()
    llm = next(row for row in llm_rows if row.bucket is None)
    tool = next(row for row in tool_rows if row.bucket is None)
    llm_total, llm_failed = llm.requests, llm.failed
    tool_total, tool_failed = tool.requests, tool.failed
    avg_ttft, p95_latency, ctx_p95 = llm.ttft, llm.latency, llm.util
    total_tokens, prompt_tokens = llm.tokens, llm.prompt
    completion_tokens, cache_read_tokens = llm.completion, llm.cached

    cards = OverviewCards(
        llm_requests=llm_total,
        tool_requests=tool_total,
        llm_error_rate=round(llm_failed / llm_total * 100, 2) if llm_total else 0.0,
        tool_error_rate=round(tool_failed / tool_total * 100, 2) if tool_total else 0.0,
        avg_ttft_ms=round(avg_ttft, 1) if avg_ttft is not None else None,
        p95_latency_ms=round(p95_latency, 1) if p95_latency is not None else None,
        total_tokens=total_tokens,
        context_util_p95=round(ctx_p95, 4) if ctx_p95 is not None else None,
        prompt_tokens=int(prompt_tokens),
        completion_tokens=int(completion_tokens),
        cache_read_tokens=int(cache_read_tokens),
        cache_hit_rate=round(cache_read_tokens / prompt_tokens * 100, 2) if prompt_tokens else 0.0,
    )

    llm_counts = {r.bucket: float(r.requests) for r in llm_rows if r.bucket is not None}
    llm_fail = {r.bucket: float(r.failed) for r in llm_rows if r.bucket is not None}
    token_map = {r.bucket: float(r.tokens) for r in llm_rows if r.bucket is not None}
    tool_counts = {r.bucket: float(r.requests) for r in tool_rows if r.bucket is not None}
    tool_fail = {r.bucket: float(r.failed) for r in tool_rows if r.bucket is not None}

    return OverviewOut(
        cards=cards,
        series={
            "llm_requests": _fill_series(start, end, step, llm_counts),
            "llm_error_rate": _fill_series(
                start,
                end,
                step,
                {
                    t: round(llm_fail.get(t, 0) / c * 100, 2)
                    for t, c in llm_counts.items()
                },
            ),
            "tool_requests": _fill_series(start, end, step, tool_counts),
            "tool_error_rate": _fill_series(
                start,
                end,
                step,
                {
                    t: round(tool_fail.get(t, 0) / c * 100, 2)
                    for t, c in tool_counts.items()
                },
            ),
            "tokens": _fill_series(start, end, step, token_map),
        },
    )


# ---- Traces ----


@router.get("/traces", response_model=TracePage)
async def list_traces(
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    agent_id: UUID | None = None,
    session_id: UUID | None = None,
    trace_id: UUID | None = None,
    roots_only: bool = False,
    window: str = Query(default="24h", pattern="^(1h|24h|7d)$"),
    start_at: datetime | None = Query(default=None, alias="start"),
    end_at: datetime | None = Query(default=None, alias="end"),
) -> TracePage:
    start, end = _resolve_range(window, start_at, end_at)

    conds = _scope(user, AgentTraceLog)
    if trace_id is not None:
        conds.append(AgentTraceLog.trace_id == trace_id)
    else:
        conds.extend([AgentTraceLog.created_at >= start, AgentTraceLog.created_at <= end])
        if roots_only:
            conds.append(AgentTraceLog.root_trace_id.is_(None))
    if status_filter:
        conds.append(AgentTraceLog.status == status_filter)
    if agent_id:
        conds.append(AgentTraceLog.agent_id == agent_id)
    if session_id:
        conds.append(AgentTraceLog.session_id == session_id)

    total = await db.scalar(
        select(func.count()).select_from(AgentTraceLog).where(*conds)
    ) or 0

    stmt = (
        select(AgentTraceLog, Session.title, Agent.name)
        .outerjoin(Session, and_(Session.id == AgentTraceLog.session_id, Session.user_id == AgentTraceLog.user_id))
        .outerjoin(Agent, and_(Agent.id == AgentTraceLog.agent_id, Agent.tenant_id == AgentTraceLog.tenant_id))
        .where(*conds)
        .order_by(AgentTraceLog.created_at.desc(), AgentTraceLog.trace_id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(stmt)).all()

    return TracePage(
        items=[
            TraceItem(
                trace_id=r[0].trace_id,
                session_id=r[0].session_id if r[0].user_id == user.id else None,
                agent_id=r[0].agent_id,
                status=r[0].status,
                iteration_count=r[0].iteration_count,
                tool_call_count=r[0].tool_call_count,
                total_tokens=r[0].total_tokens,
                duration_ms=r[0].duration_ms,
                created_at=r[0].created_at,
                session_title=r[1] if r[0].user_id == user.id else None,
                agent_name=r[2] if r[0].user_id == user.id else None,
            )
            for r in rows
        ],
        total=total,
    )


@router.get("/traces/{trace_id}")
async def get_trace(
    trace_id: UUID,
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    include_children: bool = False,
) -> dict:
    trace_query = select(AgentTraceLog, Agent.name).outerjoin(
        Agent, and_(Agent.id == AgentTraceLog.agent_id, Agent.tenant_id == AgentTraceLog.tenant_id),
    )
    row = (await db.execute(
        trace_query.where(
            AgentTraceLog.trace_id == trace_id, *_scope(user, AgentTraceLog),
        )
    )).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Trace not found")
    trace, agent_name = row
    children = []
    if include_children:
        ownership = (
            AgentTraceLog.tenant_id == trace.tenant_id,
            AgentTraceLog.user_id == trace.user_id,
            AgentTraceLog.session_id == trace.session_id,
        )
        if trace.root_trace_id is not None:
            root = (await db.execute(trace_query.where(
                AgentTraceLog.trace_id == trace.root_trace_id,
                AgentTraceLog.root_trace_id.is_(None),
                *ownership,
            ))).one_or_none()
            if root is not None:
                trace, agent_name = root
        if trace.root_trace_id is None:
            children = (await db.execute(trace_query.where(
                AgentTraceLog.root_trace_id == trace.trace_id, *ownership,
            ).order_by(AgentTraceLog.created_at, AgentTraceLog.trace_id))).all()
    trace_ids = [trace.trace_id, *(child.trace_id for child, _ in children)]

    llm_calls = (
        (await db.execute(
            select(LLMCallLog).where(
                LLMCallLog.trace_id.in_(trace_ids), LLMCallLog.user_id == trace.user_id, *_scope(user, LLMCallLog),
            )
            .order_by(LLMCallLog.call_order)
        )).scalars().all()
    )
    tool_calls = (
        (await db.execute(
            select(ToolCallLog).where(
                ToolCallLog.trace_id.in_(trace_ids), ToolCallLog.user_id == trace.user_id, *_scope(user, ToolCallLog),
            )
            .order_by(ToolCallLog.call_order)
        )).scalars().all()
    )

    def _as_dict(obj) -> dict:
        d = {c.name: getattr(obj, c.name) for c in obj.__table__.columns}
        # The drawer needs timestamps and relationship ids to explain a trace.
        # Only the internal row primary key is presentation noise.
        d.pop("id", None)
        if trace.user_id != user.id:
            permitted = {
                "trace_id", "root_trace_id", "parent_tool_span_id", "agent_id", "status", "created_at",
                "iteration", "iteration_count", "call_order", "tool_call_count", "llm_call_count",
                "duration_ms", "ttft_ms", "total_tokens", "prompt_tokens", "completion_tokens",
                "cache_read_tokens", "cache_creation_tokens", "provider", "model", "final_status",
                "is_error", "error_type", "is_compressed", "saved_tokens", "hit_max_iterations",
            }
            return {k: v for k, v in d.items() if k in permitted}
        return d

    result = {
        "trace": {**_as_dict(trace), "agent_name": agent_name if trace.user_id == user.id else None},
        "llm_calls": [_as_dict(c) for c in llm_calls],
        "tool_calls": [{**_as_dict(t), "span_id": t.id} for t in tool_calls],
    }
    if include_children:
        result["child_traces"] = [
            {**_as_dict(child), "agent_name": name if trace.user_id == user.id else None} for child, name in children
        ]
    return result


# ---- Stats ----


@router.get("/stats", response_model=list[DistributionItem])
async def get_stats(
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    by: Literal["model", "agent", "user", "tenant"] = Query(default="model"),
    metric: Literal["tokens", "duration", "error", "count"] = Query(default="tokens"),
    window: str = Query(default="7d", pattern="^(1h|24h|7d)$"),
    start_at: datetime | None = Query(default=None, alias="start"),
    end_at: datetime | None = Query(default=None, alias="end"),
) -> list[DistributionItem]:
    start, end = _resolve_range(window, start_at, end_at)

    if by == "model":
        rows = (
            await db.execute(
                select(
                    LLMCallLog.model,
                    func.count(),
                    func.coalesce(func.sum(LLMCallLog.total_tokens), 0),
                    func.coalesce(
                        func.sum(
                            case((LLMCallLog.final_status == "failed", 1), else_=0)
                        ), 0,
                    ),
                    func.avg(LLMCallLog.duration_ms),
                )
                .where(
                    LLMCallLog.created_at >= start,
                    LLMCallLog.created_at <= end,
                    LLMCallLog.model.is_not(None),
                    *_scope(user, LLMCallLog),
                )
                .group_by(LLMCallLog.model)
            )
        ).all()
        items = [
            DistributionItem(
                key=r[0],
                label=r[0],
                request_count=int(r[1]),
                total_tokens=int(r[2]),
                error_count=int(r[3]),
                avg_duration_ms=round(r[4], 1) if r[4] is not None else None,
            )
            for r in rows
        ]
        return _sort_distribution(items, metric)

    # agent / user / tenant 按 trace 聚合
    dim_col = {
        "agent": AgentTraceLog.agent_id,
        "user": AgentTraceLog.user_id,
        "tenant": AgentTraceLog.tenant_id,
    }[by]

    rows = (
        await db.execute(
            select(
                dim_col,
                func.count(),
                func.coalesce(func.sum(AgentTraceLog.total_tokens), 0),
                func.coalesce(
                    func.sum(
                        case((AgentTraceLog.status == "error", 1), else_=0)
                    ), 0,
                ),
                func.avg(AgentTraceLog.duration_ms),
            )
            .where(
                AgentTraceLog.created_at >= start,
                AgentTraceLog.created_at <= end,
                dim_col.is_not(None),
                *_scope(user, AgentTraceLog),
            )
            .group_by(dim_col)
        )
    ).all()

    keys = [r[0] for r in rows]
    labels: dict = {}
    if keys:
        id_col = {
            "agent": Agent.id,
            "user": User.id,
            "tenant": Tenant.id,
        }[by]
        name_col = {
            "agent": Agent.name,
            "user": User.username,
            "tenant": Tenant.name,
        }[by]
        label_rows = (
            await db.execute(
                select(id_col, name_col).where(id_col.in_(keys), *(
                    [Agent.tenant_id == user.tenant_id,
                     (Agent.visibility == "tenant") | (Agent.created_by == user.id)]
                    if by == "agent" else []
                ))
            )
        ).all()
        labels = {r[0]: r[1] for r in label_rows}

    items = [
        DistributionItem(
            key=str(r[0]),
            label=labels.get(r[0], str(r[0])[:8]),
            request_count=int(r[1]),
            total_tokens=int(r[2]),
            error_count=int(r[3]),
            avg_duration_ms=round(r[4], 1) if r[4] is not None else None,
        )
        for r in rows
    ]
    return _sort_distribution(items, metric)


def _sort_distribution(items: list[DistributionItem], metric: str) -> list[DistributionItem]:
    if metric == "count":
        items.sort(key=lambda i: i.request_count, reverse=True)
    elif metric == "error":
        items.sort(key=lambda i: i.error_count, reverse=True)
    elif metric == "duration":
        items.sort(key=lambda i: i.avg_duration_ms or 0, reverse=True)
    else:
        items.sort(key=lambda i: i.total_tokens, reverse=True)
    return items


# ---- Tool ranking & trend ----


@router.get("/tool-ranking", response_model=list[ToolRankItem])
async def get_tool_ranking(
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    metric: Literal["duration", "error", "count", "tokens"] = Query(default="count"),
    top: int = Query(default=20, ge=1, le=100),
    window: str = Query(default="7d", pattern="^(1h|24h|7d)$"),
    start_at: datetime | None = Query(default=None, alias="start"),
    end_at: datetime | None = Query(default=None, alias="end"),
) -> list[ToolRankItem]:
    start, end = _resolve_range(window, start_at, end_at)
    conds = [
        ToolCallLog.created_at >= start,
        ToolCallLog.created_at <= end,
        ToolCallLog.tool_name.is_not(None),
        *_scope(user, ToolCallLog),
    ]

    rows = (
        await db.execute(
            select(
                ToolCallLog.tool_name,
                func.count(),
                func.coalesce(
                    func.sum(case((ToolCallLog.is_error.is_(True), 1), else_=0)), 0,
                ),
                func.avg(ToolCallLog.duration_ms),
                func.percentile_cont(0.95).within_group(ToolCallLog.duration_ms),
                func.coalesce(func.sum(ToolCallLog.est_injected_tokens), 0),
            )
            .where(*conds)
            .group_by(ToolCallLog.tool_name)
        )
    ).all()

    items: list[ToolRankItem] = []
    for r in rows:
        total = int(r[1])
        err = int(r[2])
        items.append(
            ToolRankItem(
                tool_name=r[0],
                request_count=total,
                error_count=err,
                error_rate=round(err / total * 100, 2) if total else 0.0,
                avg_duration_ms=round(r[3], 1) if r[3] is not None else None,
                p95_duration_ms=round(r[4], 1) if r[4] is not None else None,
                total_injected_tokens=int(r[5]),
            )
        )

    if metric == "error":
        items.sort(key=lambda i: i.error_rate, reverse=True)
    elif metric == "duration":
        items.sort(key=lambda i: i.avg_duration_ms or 0, reverse=True)
    elif metric == "tokens":
        items.sort(key=lambda i: i.total_injected_tokens, reverse=True)
    else:
        items.sort(key=lambda i: i.request_count, reverse=True)
    return items[:top]


@router.get("/tools/{tool}/trend", response_model=list[ToolTrendPoint])
async def get_tool_trend(
    tool: str,
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    granularity: Literal["minute", "hour", "day"] = Query(default="hour"),
    window: str = Query(default="24h", pattern="^(1h|24h|7d)$"),
    start_at: datetime | None = Query(default=None, alias="start"),
    end_at: datetime | None = Query(default=None, alias="end"),
) -> list[ToolTrendPoint]:
    s, e = _resolve_range(window, start_at, end_at)
    step = {
        "minute": timedelta(minutes=1),
        "hour": timedelta(hours=1),
        "day": timedelta(days=1),
    }[granularity]
    _series_bounds(s, e, step)
    # Use UTC wall-clock buckets consistently with the overview endpoint.
    bucket = func.timezone(
        "UTC",
        func.date_trunc(
            granularity,
            func.timezone("UTC", ToolCallLog.created_at),
        ),
    )

    rows = (
        await db.execute(
            select(
                bucket,
                func.count(),
                func.coalesce(
                    func.sum(case((ToolCallLog.is_error.is_(True), 1), else_=0)), 0,
                ),
            )
            .where(
                ToolCallLog.tool_name == tool,
                ToolCallLog.created_at >= s,
                ToolCallLog.created_at <= e,
                *_scope(user, ToolCallLog),
            )
            .group_by(bucket)
            .order_by(bucket)
        )
    ).all()
    count_map = {r[0]: float(r[1]) for r in rows}
    error_map = {r[0]: float(r[2]) for r in rows}
    count_series = _fill_series(s, e, step, count_map)
    error_series = _fill_series(s, e, step, error_map)
    return [
        ToolTrendPoint(
            ts=point["ts"],
            request_count=int(point["value"]),
            error_count=int(error_series[index]["value"]),
        )
        for index, point in enumerate(count_series)
    ]


# ---- Quality ----


@router.get("/quality", response_model=QualityOut)
async def get_quality(
    user: Observer,
    db: Annotated[AsyncSession, Depends(get_db)],
    window: str = Query(default="7d", pattern="^(1h|24h|7d)$"),
    start_at: datetime | None = Query(default=None, alias="start"),
    end_at: datetime | None = Query(default=None, alias="end"),
) -> QualityOut:
    start, end = _resolve_range(window, start_at, end_at)
    _series_bounds(start, end, _bucket_step(window))

    row = (
        await db.execute(
            select(
                func.count(),
                func.coalesce(
                    func.sum(case((AgentTraceLog.status == "completed", 1), else_=0)), 0,
                ),
                func.coalesce(
                    func.sum(case((AgentTraceLog.status == "error", 1), else_=0)), 0,
                ),
                func.coalesce(
                    func.sum(case((AgentTraceLog.status == "interrupted", 1), else_=0)), 0,
                ),
                func.avg(AgentTraceLog.duration_ms),
                func.coalesce(func.sum(AgentTraceLog.total_tokens), 0),
                func.coalesce(func.sum(AgentTraceLog.iteration_count), 0),
                func.coalesce(func.sum(AgentTraceLog.tool_call_count), 0),
                func.coalesce(
                    func.sum(case((AgentTraceLog.is_compressed.is_(True), 1), else_=0)), 0,
                ),
                func.coalesce(func.sum(AgentTraceLog.saved_tokens), 0),
            )
            .select_from(AgentTraceLog)
            .where(
                AgentTraceLog.created_at >= start,
                AgentTraceLog.created_at <= end,
                *_scope(user, AgentTraceLog),
            )
        )
    ).one()
    count, completed, errors, interrupted, avg_dur, total_tok, llm_calls, tool_calls, comp, saved = row

    bucket_expr = _bucket_expr(AgentTraceLog.created_at, window)
    daily_rows = (
        await db.execute(
            select(
                bucket_expr,
                func.count(),
                func.coalesce(
                    func.sum(case((AgentTraceLog.status == "completed", 1), else_=0)), 0,
                ),
                func.coalesce(func.sum(AgentTraceLog.total_tokens), 0),
                func.avg(AgentTraceLog.duration_ms),
                func.coalesce(
                    func.sum(case((AgentTraceLog.is_compressed.is_(True), 1), else_=0)), 0,
                ),
                func.coalesce(func.sum(AgentTraceLog.saved_tokens), 0),
            )
            .where(
                AgentTraceLog.created_at >= start,
                AgentTraceLog.created_at <= end,
                *_scope(user, AgentTraceLog),
            )
            .group_by(bucket_expr)
            .order_by(bucket_expr)
        )
    ).all()

    return QualityOut(
        trace_count=int(count),
        success_count=int(completed),
        error_count=int(errors),
        interrupted_count=int(interrupted),
        avg_duration_ms=round(avg_dur, 1) if avg_dur is not None else None,
        avg_tokens_per_trace=round(total_tok / count, 1) if count else None,
        avg_llm_calls=round(llm_calls / count, 2) if count else None,
        avg_tool_calls=round(tool_calls / count, 2) if count else None,
        compress_count=int(comp),
        saved_tokens=int(saved),
        daily=[
            {
                "ts": r[0].isoformat(),
                "trace_count": int(r[1]),
                "success_count": int(r[2]),
                "total_tokens": int(r[3]),
                "avg_duration_ms": round(r[4], 1) if r[4] is not None else None,
                "compress_count": int(r[5]),
                "saved_tokens": int(r[6]),
            }
            for r in daily_rows
        ],
    )
