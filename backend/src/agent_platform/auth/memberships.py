"""Serialized membership changes shared by the platform API and CLI."""

from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.permissions import audit
from agent_platform.db.models import (
    Agent,
    AgentVersion,
    ChannelBinding,
    ChannelConfig,
    CronJob,
    DatasetGrant,
    GraphKnowledgeBase,
    Hook,
    KnowledgeBase,
    MCPServer,
    PetPackage,
    RemoteTool,
    Skill,
    Tenant,
    TenantMembership,
    User,
)

TenantRole = Literal["admin", "member"]


async def lock_tenant(db: AsyncSession, tenant_id: UUID) -> Tenant:
    tenant = await db.scalar(
        select(Tenant)
        .where(Tenant.id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if tenant is None:
        raise HTTPException(404, "租户不存在")
    return tenant


async def protect_last_admin(db: AsyncSession, tenant_id: UUID, user_id: UUID) -> None:
    # Serialize across different target users, then count under a fresh READ COMMITTED snapshot.
    await lock_tenant(db, tenant_id)
    other = await db.scalar(
        select(TenantMembership.user_id)
        .join(User, User.id == TenantMembership.user_id)
        .where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.role == "admin",
            TenantMembership.user_id != user_id,
            User.is_active,
        )
        .limit(1)
    )
    if other is None:
        raise HTTPException(409, "请先指定另一名有效的租户管理员")


async def set_member_role(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, role: TenantRole, actor_id: UUID | None
) -> None:
    user = await db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await lock_tenant(db, tenant_id)
    member = await db.get(TenantMembership, (tenant_id, user_id), populate_existing=True)
    if not user or not member:
        raise HTTPException(404, "请先将该用户加入租户")
    if role == "admin" and not user.is_active:
        raise HTTPException(409, "不能任命已停用账号")
    if member.role == role:
        return
    if member.role == "admin" and user.is_active:
        await protect_last_admin(db, tenant_id, user_id)
    if role == "member":
        public_agents = select(Agent.id).where(Agent.tenant_id == tenant_id, Agent.tenant_owned)
        await db.execute(
            update(Hook)
            .where(
                Hook.tenant_id == tenant_id,
                Hook.created_by == user_id,
                (Hook.scope == "tenant") | Hook.agent_id.in_(public_agents),
            )
            .values(is_enabled=False)
        )
    audit(
        db,
        actor_id,
        tenant_id,
        "membership.role",
        user_id,
        before=member.role,
        after=role,
        source="api" if actor_id else "cli",
    )
    member.role = role
    await db.flush()


async def suspend_owned(
    db: AsyncSession, tenant_id: UUID, user_id: UUID
) -> list[tuple[str, str, UUID | str]]:
    """Revoke personal connections and schedules in the membership transaction."""
    await db.execute(
        delete(DatasetGrant).where(
            DatasetGrant.tenant_id == tenant_id, DatasetGrant.user_id == user_id
        )
    )
    from agent_platform.channels.binding import unbind_external

    bindings = await db.scalars(
        select(ChannelBinding)
        .where(
            ChannelBinding.tenant_id == tenant_id,
            ChannelBinding.user_id == user_id,
            ChannelBinding.channel_id.is_not(None),
        )
        .order_by(ChannelBinding.id)
        .with_for_update()
    )
    for binding in bindings:
        await unbind_external(db, tenant_id, binding.channel_id, binding.external_id)
    await db.execute(
        update(Hook)
        .where(
            Hook.tenant_id == tenant_id,
            Hook.created_by == user_id,
        )
        .values(is_enabled=False)
    )
    personal_agents = select(Agent.id).where(
        Agent.tenant_id == tenant_id,
        Agent.created_by == user_id,
        Agent.tenant_owned.is_(False),
    )
    await db.execute(
        update(AgentVersion)
        .where(
            AgentVersion.agent_id.in_(personal_agents),
            AgentVersion.is_active,
        )
        .values(is_active=False)
    )
    for resource in (
        Agent,
        KnowledgeBase,
        GraphKnowledgeBase,
        ChannelConfig,
        MCPServer,
        RemoteTool,
    ):
        await db.execute(
            update(resource)
            .where(
                resource.tenant_id == tenant_id,
                resource.created_by == user_id,
                resource.tenant_owned.is_(False),
                resource.visibility == "tenant",
            )
            .values(visibility="private")
        )
    await db.execute(
        update(Skill)
        .where(
            Skill.tenant_id == tenant_id,
            Skill.user_id == user_id,
            Skill.is_public,
        )
        .values(is_public=False)
    )
    await db.execute(
        update(PetPackage)
        .where(
            PetPackage.tenant_id == tenant_id,
            PetPackage.owner_id == user_id,
            PetPackage.visibility == "tenant",
        )
        .values(visibility="private")
    )
    actions = []
    for model, column, values, manager, method in (
        (
            CronJob,
            CronJob.id,
            {"is_active": False, "schedule_version": uuid4()},
            "scheduler",
            "remove_job",
        ),
        (
            ChannelConfig,
            ChannelConfig.id,
            {"status": "disabled", "transport_version": uuid4()},
            "channel_connection_manager",
            "stop_channel",
        ),
        (
            MCPServer,
            MCPServer.id,
            {"is_active": False, "status": "disconnected"},
            "mcp_manager",
            "remove_server",
        ),
        (RemoteTool, RemoteTool.name, {"is_active": False}, "remote_manager", "remove_tool"),
    ):
        conditions = [model.tenant_id == tenant_id]
        if model is CronJob:
            conditions.append(CronJob.user_id == user_id)
        else:
            conditions.extend([model.created_by == user_id, model.tenant_owned.is_(False)])
        ids = await db.scalars(update(model).where(*conditions).values(**values).returning(column))
        actions.extend((manager, method, key) for key in ids)
    return actions


async def tenant_connections(
    db: AsyncSession, tenant_id: UUID
) -> list[tuple[str, str, UUID | str]]:
    """Detach the live services without rewriting owners' configuration on a tenant pause."""
    actions = []
    for model, column, manager, method in (
        (CronJob, CronJob.id, "scheduler", "remove_job"),
        (ChannelConfig, ChannelConfig.id, "channel_connection_manager", "stop_channel"),
        (MCPServer, MCPServer.id, "mcp_manager", "remove_server"),
        (RemoteTool, RemoteTool.name, "remote_manager", "remove_tool"),
    ):
        keys = await db.scalars(select(column).where(model.tenant_id == tenant_id))
        actions.extend((manager, method, key) for key in keys)
    return actions


async def release_connections(state, actions) -> None:
    import inspect

    import structlog

    for manager, method, key in actions:
        instance = getattr(state, manager, None)
        if instance:
            try:
                result = getattr(instance, method)(key)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                structlog.get_logger().exception(
                    "membership_release_failed", manager=manager, key=str(key)
                )
