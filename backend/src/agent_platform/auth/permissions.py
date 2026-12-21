"""Platform privileges, verified tenant roles and per-resource capabilities."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.db.models import AuditLog, Tenant, TenantMembership, User


def platform_role(user: User) -> str:
    # A legacy global admin has no authority outside explicit memberships.
    return "superadmin" if user.role == "superadmin" else "user"


def profile_permissions(user: User, role: str | None) -> dict:
    platform = platform_role(user)
    permissions = []
    if platform == "superadmin":
        permissions.append("platform.manage")
    if role in ("member", "admin"):
        permissions += ["resources.own", "resources.use", "usage.personal"]
    if role == "admin":
        permissions += [
            "members.manage",
            "resources.manage",
            "models.manage",
            "usage.tenant",
            "audit.tenant",
            "quota.manage",
        ]
    return {"platform_role": platform, "tenant_role": role, "permissions": permissions}


async def tenant_role(db: AsyncSession, user_id: UUID, tenant_id: UUID) -> str | None:
    return await db.scalar(
        select(TenantMembership.role)
        .join(Tenant, Tenant.id == TenantMembership.tenant_id)
        .join(User, User.id == TenantMembership.user_id)
        .where(Tenant.id == tenant_id, User.id == user_id, Tenant.is_active, User.is_active)
    )


async def is_tenant_admin(db: AsyncSession, user_id: UUID, tenant_id: UUID) -> bool:
    return await tenant_role(db, user_id, tenant_id) == "admin"


async def require_tenant_admin(db: AsyncSession, user_id: UUID, tenant_id: UUID) -> None:
    if not await is_tenant_admin(db, user_id, tenant_id):
        raise HTTPException(403, "需要该租户的管理员权限")


def managed_filter(model, user_id: UUID, tenant_id: UUID, admin: bool):
    """Shared personal resources remain writable by their creator only."""
    own = and_(model.tenant_owned.is_(False), model.created_by == user_id)
    return and_(
        model.tenant_id == tenant_id, or_(own, model.tenant_owned.is_(True)) if admin else own
    )


def visible_filter(model, user_id: UUID, tenant_id: UUID):
    return and_(
        model.tenant_id == tenant_id,
        or_(
            model.visibility == "tenant",
            and_(model.tenant_owned.is_(False), model.created_by == user_id),
        ),
    )


def can_manage(resource, user_id: UUID, tenant_id: UUID, admin: bool) -> bool:
    if resource.tenant_id != tenant_id:
        return False
    return admin if getattr(resource, "tenant_owned", False) else resource.created_by == user_id


def require_operational(resource) -> None:
    if resource.is_suspended:
        raise HTTPException(409, "该资源已由租户管理员暂停，请联系管理员解除限制")


async def require_management(db: AsyncSession, resource, user: User) -> None:
    admin = bool(resource.tenant_owned) and await is_tenant_admin(db, user.id, user.tenant_id)
    if not can_manage(resource, user.id, user.tenant_id, admin):
        raise HTTPException(403, "没有此资源的管理权限")


async def check_creation(db: AsyncSession, user: User, tenant_owned: bool, visibility: str) -> None:
    if tenant_owned:
        await require_tenant_admin(db, user.id, user.tenant_id)
        if visibility != "tenant":
            raise HTTPException(422, "租户公共资源需要设为租户可见")


def audit(
    db: AsyncSession,
    user_id: UUID | None,
    tenant_id: UUID | None,
    action: str,
    resource: UUID | str,
    **details,
) -> None:
    db.add(
        AuditLog(
            user_id=user_id,
            tenant_id=tenant_id,
            action=action,
            resource=str(resource),
            details=details or None,
        )
    )


def management_condition(model, user_id: UUID, tenant_id: UUID):
    """For single-object writes, include management permission in the locking query."""
    admin = (
        select(TenantMembership.user_id)
        .where(
            TenantMembership.user_id == user_id,
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.role == "admin",
        )
        .exists()
    )
    return and_(
        model.tenant_id == tenant_id,
        or_(
            and_(model.tenant_owned.is_(False), model.created_by == user_id),
            and_(model.tenant_owned.is_(True), admin),
        ),
    )
