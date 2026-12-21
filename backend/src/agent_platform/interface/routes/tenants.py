"""Platform tenant and tenant-user management routes."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import ExecutionUser, SuperAdminUser, require_expected_tenant
from agent_platform.auth.memberships import (
    TenantRole,
    lock_tenant,
    protect_last_admin,
    release_connections,
    set_member_role,
    suspend_owned,
    tenant_connections,
)
from agent_platform.auth.permissions import audit, require_tenant_admin
from agent_platform.db.connection import get_db
from agent_platform.db.models import (
    Agent,
    AuditLog,
    Base,
    KnowledgeBase,
    Tenant,
    TenantMembership,
    User,
    UserProfile,
)

router = APIRouter(prefix="/api/admin/tenants", tags=["admin-tenants"])


class TenantOut(BaseModel):
    id: UUID
    name: str
    slug: str
    is_active: bool
    users_count: int = 0
    agents_count: int = 0
    knowledge_bases_count: int = 0
    created_at: datetime


class TenantCreate(BaseModel):
    admin_username: str | None = Field(default=None, min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    slug: str = Field(..., min_length=2, max_length=64)


class TenantUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    slug: str | None = Field(default=None, min_length=2, max_length=64)
    is_active: bool | None = None


class TenantUserOut(BaseModel):
    id: UUID
    tenant_id: UUID
    username: str
    email: str
    display_name: str | None = None
    role: TenantRole
    is_active: bool
    created_at: datetime


class MemberRoleChange(BaseModel):
    role: TenantRole


class MemberInvite(BaseModel):
    username: str = Field(min_length=1, max_length=64)


async def member_manager(
    tenant_id: UUID, user: ExecutionUser, db: Annotated[AsyncSession, Depends(get_db)],
    expected: Annotated[UUID | None, Header(alias="X-Expected-Tenant-ID")] = None,
) -> User:
    if user.role != "superadmin":
        require_expected_tenant(user, expected)
        if user.tenant_id != tenant_id:
            raise HTTPException(403, "只能管理当前租户的成员")
        await require_tenant_admin(db, user.id, tenant_id)
    return user


MemberManager = Annotated[User, Depends(member_manager)]


class TenantMemberAssign(BaseModel):
    user_ids: list[UUID] = Field(..., min_length=1)


def _normalize_slug(value: str) -> str:
    slug = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise HTTPException(
            status_code=422,
            detail="租户标识只能包含小写字母、数字和连字符",
        )
    return slug


async def _get_tenant_or_404(db: AsyncSession, tenant_id: UUID) -> Tenant:
    tenant = await db.scalar(select(Tenant).where(Tenant.id == tenant_id))
    if not tenant:
        raise HTTPException(status_code=404, detail="租户不存在")
    return tenant


async def _ensure_slug_available(
    db: AsyncSession, slug: str, exclude_id: UUID | None = None
) -> None:
    query = select(Tenant.id).where(Tenant.slug == slug)
    if exclude_id:
        query = query.where(Tenant.id != exclude_id)
    if await db.scalar(query):
        raise HTTPException(status_code=409, detail="租户标识已存在")


@router.get("", response_model=list[TenantOut])
async def list_tenants(
    _superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    result = await db.execute(
        select(
            Tenant,
            select(func.count(TenantMembership.user_id))
            .where(TenantMembership.tenant_id == Tenant.id)
            .correlate(Tenant)
            .scalar_subquery(),
            select(func.count(Agent.id))
            .where(Agent.tenant_id == Tenant.id)
            .correlate(Tenant)
            .scalar_subquery(),
            select(func.count(KnowledgeBase.id))
            .where(KnowledgeBase.tenant_id == Tenant.id)
            .correlate(Tenant)
            .scalar_subquery(),
        ).order_by(Tenant.created_at)
    )
    return [
        {
            "id": tenant.id,
            "name": tenant.name,
            "slug": tenant.slug,
            "is_active": tenant.is_active,
            "users_count": users_count,
            "agents_count": agents_count,
            "knowledge_bases_count": knowledge_bases_count,
            "created_at": tenant.created_at,
        }
        for tenant, users_count, agents_count, knowledge_bases_count in result.all()
    ]


@router.post("", response_model=TenantOut, status_code=status.HTTP_201_CREATED)
async def create_tenant(
    req: TenantCreate,
    _superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    slug = _normalize_slug(req.slug)
    await _ensure_slug_available(db, slug)
    first_admin = None
    if req.admin_username is not None:
        first_admin = await db.scalar(select(User.id).where(
            User.username == req.admin_username.strip(), User.is_active,
        ).with_for_update())
        if first_admin is None:
            raise HTTPException(422, "请填写有效管理员的完整用户名")
    # Clients that create an empty tenant can assign its first admin before activation.
    tenant = Tenant(name=req.name.strip(), slug=slug, is_active=first_admin is not None)
    db.add(tenant)
    await db.flush()
    audit(db, _superadmin.id, tenant.id, "tenant.create", tenant.id, active=tenant.is_active)
    if first_admin:
        db.add(TenantMembership(tenant_id=tenant.id, user_id=first_admin, role="admin"))
        audit(db, _superadmin.id, tenant.id, "membership.role", first_admin, after="admin")
        await db.flush()
    return {
        "id": tenant.id,
        "name": tenant.name,
        "slug": tenant.slug,
        "is_active": tenant.is_active,
        "users_count": int(first_admin is not None),
        "agents_count": 0,
        "knowledge_bases_count": 0,
        "created_at": tenant.created_at,
    }


@router.put("/{tenant_id}", response_model=TenantOut)
async def update_tenant(
    tenant_id: UUID,
    req: TenantUpdate,
    request: Request,
    superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    tenant = await lock_tenant(db, tenant_id)
    actions = []
    if req.name is not None:
        tenant.name = req.name.strip()
    if req.slug is not None:
        slug = _normalize_slug(req.slug)
        await _ensure_slug_available(db, slug, tenant.id)
        tenant.slug = slug
    if req.is_active is not None and req.is_active != tenant.is_active:
        if req.is_active:
            admin_id = await db.scalar(select(TenantMembership.user_id)
                .join(User, User.id == TenantMembership.user_id)
                .where(TenantMembership.tenant_id == tenant_id, TenantMembership.role == "admin",
                       User.is_active).limit(1))
            if not admin_id:
                raise HTTPException(409, "请先为该租户指定有效管理员")
        else:
            actions = await tenant_connections(db, tenant_id)
        tenant.is_active = req.is_active
        audit(db, superadmin.id, tenant_id, "tenant.active", tenant_id, active=req.is_active)
    await db.flush()

    counts = await db.execute(
        select(
            select(func.count(TenantMembership.user_id))
            .where(TenantMembership.tenant_id == tenant.id)
            .scalar_subquery(),
            select(func.count(Agent.id)).where(Agent.tenant_id == tenant.id).scalar_subquery(),
            select(func.count(KnowledgeBase.id))
            .where(KnowledgeBase.tenant_id == tenant.id)
            .scalar_subquery(),
        )
    )
    users_count, agents_count, knowledge_bases_count = counts.one()
    if actions:
        await db.commit()
        await release_connections(request.app.state, actions)
    return {
        "id": tenant.id,
        "name": tenant.name,
        "slug": tenant.slug,
        "is_active": tenant.is_active,
        "users_count": users_count,
        "agents_count": agents_count,
        "knowledge_bases_count": knowledge_bases_count,
        "created_at": tenant.created_at,
    }


@router.delete("/{tenant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tenant(
    tenant_id: UUID,
    superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    tenant = await lock_tenant(db, tenant_id)
    if await db.scalar(select(select(TenantMembership.user_id).where(
        TenantMembership.tenant_id == tenant_id
    ).exists())):
        raise HTTPException(409, "租户仍有成员，不能删除")

    # There are no foreign keys. A departed member's workspace, connections and
    # other retained records still belong to this tenant. UI selections and
    # independent audit history are not business resources.
    resources = [
        select(1).select_from(table).where(table.c.tenant_id == tenant_id).exists()
        for table in Base.metadata.tables.values()
        if "tenant_id" in table.c
        and table not in (User.__table__, AuditLog.__table__, TenantMembership.__table__)
    ]
    if await db.scalar(select(or_(*resources))):
        raise HTTPException(409, "租户仍有业务数据，不能删除。可改为停用租户")
    audit(db, superadmin.id, tenant_id, "tenant.delete", tenant_id)
    await db.delete(tenant)


@router.get("/{tenant_id}/users", response_model=list[TenantUserOut])
async def list_tenant_users(
    tenant_id: UUID,
    _manager: MemberManager,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    await _get_tenant_or_404(db, tenant_id)
    result = await db.execute(
        select(User, UserProfile.display_name, TenantMembership.role)
        .join(TenantMembership, TenantMembership.user_id == User.id)
        .outerjoin(UserProfile, (UserProfile.user_id == User.id) & (UserProfile.tenant_id == tenant_id))
        .where(TenantMembership.tenant_id == tenant_id)
        .order_by(User.created_at)
    )
    return [
        {
            "id": user.id,
            "tenant_id": tenant_id,
            "username": user.username,
            "email": user.email,
            "display_name": display_name,
            "role": role,
            "is_active": user.is_active,
            "created_at": user.created_at,
        }
        for user, display_name, role in result.all()
    ]


@router.put("/{tenant_id}/users")
async def assign_tenant_users(
    tenant_id: UUID,
    req: TenantMemberAssign,
    _superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    tenant = await lock_tenant(db, tenant_id)
    result = await db.execute(select(User.id).where(User.id.in_(req.user_ids)))
    existing_user_ids = set(result.scalars().all())
    missing = set(req.user_ids) - existing_user_ids
    if missing:
        raise HTTPException(status_code=404, detail="部分用户不存在")
    existing_result = await db.execute(
        select(TenantMembership.user_id).where(
            TenantMembership.tenant_id == tenant.id,
            TenantMembership.user_id.in_(req.user_ids),
        )
    )
    already_member_ids = set(existing_result.scalars().all())
    for user_id in existing_user_ids - already_member_ids:
        db.add(TenantMembership(tenant_id=tenant.id, user_id=user_id))
        audit(db, _superadmin.id, tenant_id, "membership.add", user_id)
    await db.flush()
    return {"message": "租户成员已添加", "added_count": len(existing_user_ids - already_member_ids)}


@router.post("/{tenant_id}/members")
async def add_member(tenant_id: UUID, req: MemberInvite, manager: MemberManager,
                     db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    tenant = await lock_tenant(db, tenant_id)
    if manager.role != "superadmin":
        await require_tenant_admin(db, manager.id, tenant_id)
    if not tenant.is_active and manager.role != "superadmin":
        raise HTTPException(409, "不能向已停用租户添加成员")
    target = await db.scalar(select(User.id).where(User.username == req.username.strip(), User.is_active))
    if not target:
        raise HTTPException(404, "找不到有效账号，请填写完整用户名")
    if await db.get(TenantMembership, (tenant_id, target)):
        raise HTTPException(409, "该用户已是租户成员")
    db.add(TenantMembership(tenant_id=tenant_id, user_id=target, role="member"))
    audit(db, manager.id, tenant_id, "membership.add", target)
    await db.flush()
    return {"user_id": target, "role": "member"}


@router.put("/{tenant_id}/users/{user_id}/role", status_code=204)
async def update_member_role(tenant_id: UUID, user_id: UUID, req: MemberRoleChange,
                             actor: SuperAdminUser, db: Annotated[AsyncSession, Depends(get_db)]) -> None:
    await set_member_role(db, tenant_id, user_id, req.role, actor.id)


@router.delete("/{tenant_id}/users/{user_id}", status_code=204)
async def remove_tenant_user(tenant_id: UUID, user_id: UUID, manager: MemberManager,
                             request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> None:
    user = await db.scalar(select(User).where(User.id == user_id).with_for_update()
                           .execution_options(populate_existing=True))
    await lock_tenant(db, tenant_id)
    member = await db.get(TenantMembership, (tenant_id, user_id), populate_existing=True)
    if not user or not member:
        raise HTTPException(404, "用户不属于该租户")
    if manager.role != "superadmin":
        await require_tenant_admin(db, manager.id, tenant_id)
        if member.role != "member":
            raise HTTPException(403, "仅超级管理员可调整租户管理员")
    if member.role == "admin" and user.is_active:
        await protect_last_admin(db, tenant_id, user_id)
    if user.tenant_id == tenant_id:
        replacement = await db.scalar(select(Tenant.id)
            .join(TenantMembership, Tenant.id == TenantMembership.tenant_id)
            .where(TenantMembership.user_id == user.id, Tenant.id != tenant_id, Tenant.is_active)
            .order_by(Tenant.name, Tenant.id).limit(1))
        if replacement:
            user.tenant_id = replacement
        # No replacement: leave a stale selection, which authorizes no business access.
    actions = await suspend_owned(db, tenant_id, user_id)
    audit(db, manager.id, tenant_id, "membership.remove", user_id, before=member.role)
    await db.delete(member)
    await db.commit()
    await release_connections(request.app.state, actions)
