"""Platform user management routes for super administrators."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from agent_platform.auth.dependencies import SuperAdminUser
from agent_platform.auth.memberships import protect_last_admin, release_connections, suspend_owned
from agent_platform.auth.password import (
    NewPassword,
    async_hash_password,
    replace_password,
    revoke_login_sessions,
)
from agent_platform.auth.permissions import audit, platform_role
from agent_platform.db.connection import get_db
from agent_platform.db.models import Hook, Tenant, TenantMembership, User, UserConfig, UserProfile

router = APIRouter(prefix="/api/admin/users", tags=["admin-users"])


class UserAdminOut(BaseModel):
    id: UUID
    username: str
    email: str
    display_name: str | None = None
    role: str
    is_active: bool
    active_tenant_id: UUID
    tenant_ids: list[UUID]
    created_at: datetime


class UserAdminCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    email: EmailStr
    password: NewPassword
    display_name: str | None = Field(default=None, max_length=128)
    role: str = Field(default="user", pattern="^(user|superadmin)$")
    tenant_ids: list[UUID] = Field(..., min_length=1)
    active_tenant_id: UUID | None = None


class UserAdminUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=3, max_length=64)
    email: EmailStr | None = None
    display_name: str | None = Field(default=None, max_length=128)
    password: NewPassword | None = None
    role: str | None = Field(default=None, pattern="^(user|superadmin)$")
    is_active: bool | None = None


def _user_to_dict(user: User, display_name: str | None) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "display_name": display_name,
        "role": platform_role(user),
        "is_active": user.is_active,
        "active_tenant_id": user.tenant_id,
        "tenant_ids": [membership.tenant_id for membership in user.memberships],
        "created_at": user.created_at,
    }


async def _validate_tenants(
    db: AsyncSession, tenant_ids: list[UUID]
) -> list[UUID]:
    unique_ids = list(dict.fromkeys(tenant_ids))
    result = await db.execute(
        select(Tenant.id).where(Tenant.id.in_(unique_ids), Tenant.is_active)
    )
    existing_ids = set(result.scalars().all())
    if existing_ids != set(unique_ids):
        raise HTTPException(status_code=404, detail="部分租户不存在或已停用")
    return unique_ids


@router.get("", response_model=list[UserAdminOut])
async def list_users(
    _superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    result = await db.execute(
        select(User, UserProfile.display_name)
        .options(selectinload(User.memberships))
        .outerjoin(
            UserProfile,
            (UserProfile.user_id == User.id) & (UserProfile.tenant_id == User.tenant_id),
        )
        .order_by(User.created_at)
    )
    return [_user_to_dict(user, display_name) for user, display_name in result.all()]


@router.post("", response_model=UserAdminOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    req: UserAdminCreate,
    _superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    duplicate = await db.scalar(
        select(User.id).where(or_(User.username == req.username, User.email == req.email))
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="用户名或邮箱已存在")
    tenant_ids = await _validate_tenants(db, req.tenant_ids)
    active_tenant_id = req.active_tenant_id or tenant_ids[0]
    if active_tenant_id not in tenant_ids:
        raise HTTPException(status_code=400, detail="当前租户必须包含在所属租户中")

    user = User(
        username=req.username,
        email=str(req.email),
        password_hash=await async_hash_password(req.password),
        role=req.role,
        tenant_id=active_tenant_id,
    )
    db.add(user)
    await db.flush()
    for tenant_id in tenant_ids:
        db.add(TenantMembership(tenant_id=tenant_id, user_id=user.id))
    profile = UserProfile(user_id=user.id, tenant_id=active_tenant_id, display_name=req.display_name)
    db.add(profile)
    db.add(UserConfig(user_id=user.id))
    await db.flush()
    await db.refresh(user, attribute_names=["memberships"])
    return _user_to_dict(user, profile.display_name)


@router.put("/{user_id}", response_model=UserAdminOut)
async def update_user(
    user_id: UUID,
    req: UserAdminUpdate,
    request: Request,
    superadmin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    if req.is_active is False or req.role is not None:
        # Acquire in a stable order before locking a target. A concurrent demotion
        # must not leave two superadmins able to remove each other.
        active_platform_admins = set(await db.scalars(select(User.id).where(
            User.role == "superadmin", User.is_active,
        ).order_by(User.id).with_for_update()))
        if superadmin.id not in active_platform_admins:
            raise HTTPException(403, "平台管理权限已变更")
    result = await db.execute(
        select(User).options(selectinload(User.memberships)).where(User.id == user_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user.id == superadmin.id and (req.role is not None or req.is_active is False):
        raise HTTPException(status_code=400, detail="不能修改自己的角色或激活状态")
    if req.username is not None and req.username != user.username:
        if await db.scalar(
            select(User.id).where(User.username == req.username, User.id != user.id)
        ):
            raise HTTPException(status_code=409, detail="用户名已存在")
        user.username = req.username
    if req.email is not None and req.email != user.email:
        if await db.scalar(
            select(User.id).where(User.email == req.email, User.id != user.id)
        ):
            raise HTTPException(status_code=409, detail="邮箱已存在")
        user.email = str(req.email)
    if req.password is not None:
        await replace_password(db, user, req.password)
    actions = []
    if req.is_active is False and user.is_active:
        if req.password is None:
            await revoke_login_sessions(db, user)
        for membership in sorted(user.memberships, key=lambda m: m.tenant_id):
            if membership.role == "admin":
                await protect_last_admin(db, membership.tenant_id, user.id)
            actions.extend(await suspend_owned(db, membership.tenant_id, user.id))
    if req.is_active is False or (req.role is not None and req.role != "superadmin"):
        await db.execute(update(Hook).where(
            Hook.created_by == user.id, Hook.scope == "global",
        ).values(is_enabled=False))
    if req.role is not None:
        audit(db, superadmin.id, None, "platform.role", user.id, before=user.role, after=req.role)
        user.role = req.role
    if req.is_active is not None:
        audit(db, superadmin.id, None, "platform.active", user.id, active=req.is_active)
        user.is_active = req.is_active
    profile = await db.scalar(
        select(UserProfile).where(
            UserProfile.user_id == user.id,
            UserProfile.tenant_id == user.tenant_id,
        )
    )
    if not profile:
        profile = UserProfile(user_id=user.id, tenant_id=user.tenant_id)
        db.add(profile)
    if "display_name" in req.model_fields_set:
        profile.display_name = req.display_name
    await db.flush()
    response = _user_to_dict(user, profile.display_name)
    if actions:
        await db.commit()
        await release_connections(request.app.state, actions)
    return response
