"""Tenant governance sees operational metadata, never somebody else's configuration."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import case, func, literal, select, union_all, update

from agent_platform.auth.dependencies import AdminUser, DbSession, SuperAdminUser
from agent_platform.auth.memberships import lock_tenant, release_connections
from agent_platform.auth.permissions import audit, require_tenant_admin
from agent_platform.core.auto_title import KEY_MODEL_ID, tenant_title_model
from agent_platform.core.metering import monthly_usage, today_utc
from agent_platform.db.models import (
    Agent,
    AgentVersion,
    ChannelConfig,
    CronJob,
    GraphKnowledgeBase,
    KnowledgeBase,
    LLMModel,
    MCPServer,
    PetPackage,
    RemoteTool,
    Skill,
    SystemConfig,
    Tenant,
    TenantMembership,
    TenantUsageDaily,
    User,
)

router = APIRouter(prefix="/api/governance", tags=["governance"])


class Limits(BaseModel):
    monthly_token_limit: int | None = Field(default=None, ge=0, le=9_007_199_254_740_991)
    active_job_limit: int | None = Field(default=None, ge=0, le=1_000_000)
    agent_api_enabled: bool = True
    title_model_id: UUID | None = None


class Usage(Limits):
    monthly_tokens: int
    active_jobs: int


async def _usage(db: DbSession, tenant: Tenant) -> Usage:
    return Usage(
        monthly_tokens=await monthly_usage(db, tenant.id),
        active_jobs=await db.scalar(
            select(func.count(CronJob.id)).where(
                CronJob.tenant_id == tenant.id,
                CronJob.is_active,
            )
        )
        or 0,
        monthly_token_limit=tenant.monthly_token_limit,
        active_job_limit=tenant.active_job_limit,
        agent_api_enabled=tenant.agent_api_enabled,
        title_model_id=await tenant_title_model(db, tenant.id),
    )


@router.get("/limits")
async def tenant_limits(admin: AdminUser, db: DbSession) -> Usage:
    return await _usage(db, await db.get(Tenant, admin.tenant_id))


@router.patch("/limits")
async def set_limits(req: Limits, admin: AdminUser, db: DbSession) -> Usage:
    tenant = await lock_tenant(db, admin.tenant_id)
    await require_tenant_admin(db, admin.id, tenant.id)
    changes = req.model_dump(exclude_unset=True)
    if "title_model_id" in changes:
        from agent_platform.llm.catalog import available_model_filter

        title_id = changes.pop("title_model_id")
        if title_id and not await db.scalar(
            select(LLMModel.id).where(LLMModel.id == title_id, available_model_filter(tenant.id))
        ):
            raise HTTPException(422, "请选择本租户已启用的模型")
        key = f"{KEY_MODEL_ID}.{tenant.id}"
        await db.merge(SystemConfig(key=key, value=str(title_id) if title_id else ""))
        audit(
            db,
            admin.id,
            tenant.id,
            "tenant.title_model",
            tenant.id,
            model_id=str(title_id) if title_id else None,
        )
    before = {field: getattr(tenant, field) for field in changes}
    for field, value in changes.items():
        setattr(tenant, field, value)
    audit(db, admin.id, tenant.id, "tenant.limits", tenant.id, before=before, after=changes)
    await db.flush()
    return await _usage(db, tenant)


class PlatformSummary(BaseModel):
    id: UUID
    name: str
    is_active: bool
    admins: int
    tokens: int
    requests: int


@router.get("/platform")
async def platform_summary(_actor: SuperAdminUser, db: DbSession) -> list[PlatformSummary]:
    """Platform recovery stays available even without an active selected membership."""
    usage = (
        select(
            TenantUsageDaily.tenant_id.label("tenant_id"),
            func.sum(TenantUsageDaily.total_tokens).label("tokens"),
            func.sum(TenantUsageDaily.request_count).label("requests"),
        )
        .where(TenantUsageDaily.date >= today_utc().replace(day=1))
        .group_by(TenantUsageDaily.tenant_id)
        .subquery()
    )
    admins = (
        select(func.count())
        .select_from(TenantMembership)
        .join(
            User,
            User.id == TenantMembership.user_id,
        )
        .where(
            TenantMembership.tenant_id == Tenant.id,
            TenantMembership.role == "admin",
            User.is_active,
        )
    )
    rows = (
        await db.execute(
            select(
                Tenant.id,
                Tenant.name,
                Tenant.is_active,
                admins.scalar_subquery().label("admins"),
                func.coalesce(usage.c.tokens, 0).label("tokens"),
                func.coalesce(usage.c.requests, 0).label("requests"),
            )
            .outerjoin(usage, usage.c.tenant_id == Tenant.id)
            .order_by(Tenant.name, Tenant.id)
        )
    ).all()
    return [PlatformSummary.model_validate(row._mapping) for row in rows]


# Keys are a fixed allow-list. The client never supplies a table or column name.
RESOURCES = {
    "agent": Agent,
    "channel": ChannelConfig,
    "cron": CronJob,
    "knowledge": KnowledgeBase,
    "graph": GraphKnowledgeBase,
    "mcp": MCPServer,
    "remote": RemoteTool,
    "skill": Skill,
    "pet": PetPackage,
}


class ResourceItem(BaseModel):
    kind: str
    id: UUID
    owner_id: UUID | None
    owner: str | None
    name: str | None
    tenant_owned: bool
    shared: bool
    active: bool
    suspended: bool
    created_at: datetime | None


class ResourcePage(BaseModel):
    items: list[ResourceItem]
    total: int


def _metadata(kind: str, model, admin: User):
    owned = getattr(model, "tenant_owned", literal(False))
    if model is Skill:
        owner, active, shared = model.user_id, model.is_public, model.is_public
    elif model is PetPackage:
        owner, active, shared = (
            model.owner_id,
            model.status == "active",
            model.visibility == "tenant",
        )
    elif model is CronJob:
        owner, active, shared = model.user_id, model.is_active, literal(False)
    else:
        owner = model.created_by
        active = model.status == "enabled" if model is ChannelConfig else model.is_active
        shared = model.visibility == "tenant"
    query = (
        select(
            literal(kind).label("kind"),
            model.id,
            owner.label("owner_id"),
            User.username.label("owner"),
            case((shared | owned | (owner == admin.id), model.name)).label("name"),
            owned.label("tenant_owned"),
            shared.label("shared"),
            active.label("active"),
            model.is_suspended.label("suspended"),
            model.created_at,
        )
        .select_from(model)
        .outerjoin(User, User.id == owner)
        .where(model.tenant_id == admin.tenant_id)
    )
    if model is PetPackage:
        query = query.where(shared | model.is_suspended)
    return query


@router.get("/resources")
async def list_resources(
    admin: AdminUser,
    db: DbSession,
    kind: str | None = None,
    owner_id: UUID | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ResourcePage:
    if kind is not None and kind not in RESOURCES:
        raise HTTPException(422, "未知资源类型")
    items = union_all(
        *(
            _metadata(name, model, admin)
            for name, model in RESOURCES.items()
            if kind is None or kind == name
        )
    ).subquery()
    query = select(items)
    if owner_id:
        query = query.where(items.c.owner_id == owner_id)
    count = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (
        await db.execute(
            query.order_by(items.c.suspended.desc(), items.c.created_at.desc(), items.c.id)
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
    ).mappings()
    return ResourcePage(items=[ResourceItem.model_validate(row) for row in rows], total=count or 0)


class Suspension(BaseModel):
    suspended: bool
    reason: str = Field(min_length=1, max_length=200, pattern=r".*\S.*")


@router.put("/resources/{kind}/{resource_id}/suspension", status_code=204)
async def change_suspension(
    kind: str,
    resource_id: UUID,
    body: Suspension,
    admin: AdminUser,
    db: DbSession,
    request: Request,
) -> None:
    model = RESOURCES.get(kind)
    if model is None:
        raise HTTPException(404, "未知资源类型")
    item = await db.scalar(
        select(model)
        .where(
            model.id == resource_id,
            model.tenant_id == admin.tenant_id,
        )
        .with_for_update()
    )
    if item is None or (
        model is PetPackage and item.visibility != "tenant" and not item.is_suspended
    ):
        raise HTTPException(404, "资源不存在")
    await require_tenant_admin(db, admin.id, admin.tenant_id)
    if item.is_suspended == body.suspended:
        return
    item.is_suspended = body.suspended
    actions = []
    # Lifting a restriction never triggers a task or opens a connection on the owner's behalf.
    if model is PetPackage:
        item.status = "taken_down" if body.suspended else "active"
    elif body.suspended:
        if model is Skill:
            item.is_public = False
        elif model is ChannelConfig:
            item.status = "disabled"
            item.transport_version = uuid4()
            actions.append(("channel_connection_manager", "stop_channel", item.id))
        else:
            item.is_active = False
            if model is CronJob:
                item.schedule_version = uuid4()
                actions.append(("scheduler", "remove_job", item.id))
            elif model is MCPServer:
                item.status = "disconnected"
                actions.append(("mcp_manager", "remove_server", item.id))
            elif model is RemoteTool:
                actions.append(("remote_manager", "remove_tool", item.name))
            elif model is Agent:
                await db.execute(
                    update(AgentVersion)
                    .where(
                        AgentVersion.agent_id == item.id,
                        AgentVersion.is_active,
                    )
                    .values(is_active=False)
                )
    action = "suspend" if body.suspended else "release"
    audit(db, admin.id, admin.tenant_id, f"{kind}.{action}", item.id, reason=body.reason.strip())
    await db.commit()
    await release_connections(request.app.state, actions)
