"""Super administrator and tenant-management tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_platform.auth.dependencies import require_admin, require_superadmin
from agent_platform.db.models import Base, TenantMembership, User, UserProfile
from agent_platform.interface.routes.tenants import (
    TenantCreate,
    TenantMemberAssign,
    _normalize_slug,
)
from agent_platform.interface.routes.users import UserAdminCreate, UserAdminUpdate, list_users


@pytest.mark.asyncio
async def test_platform_role_does_not_grant_tenant_admin() -> None:
    user = SimpleNamespace(role="superadmin", id=uuid4(), tenant_id=uuid4())
    db = AsyncMock()
    db.scalar.return_value = "member"
    with pytest.raises(HTTPException) as exc:
        await require_admin(user, db)
    assert exc.value.status_code == 403
    db.scalar.return_value = "admin"
    assert await require_admin(user, db) is user
    assert await require_superadmin(user) is user


@pytest.mark.asyncio
async def test_admin_cannot_access_superadmin_dependency() -> None:
    with pytest.raises(HTTPException) as exc:
        await require_superadmin(SimpleNamespace(role="admin"))
    assert exc.value.status_code == 403


def test_tenant_slug_normalization_and_validation() -> None:
    assert _normalize_slug(" Example-Tenant ") == "example-tenant"
    with pytest.raises(HTTPException):
        _normalize_slug("示例 租户")


def test_tenant_and_user_schema_role_limits() -> None:
    assert TenantCreate(name="示例租户", slug="example").slug == "example"
    assert UserAdminCreate(
        username="alice",
        email="alice@example.com",
        password="password123",
        role="user",
        tenant_ids=["00000000-0000-0000-0000-000000000001"],
    ).role == "user"
    with pytest.raises(ValidationError):
        UserAdminUpdate(role="admin")
    assert UserAdminUpdate(role="superadmin").role == "superadmin"
    with pytest.raises(ValidationError):
        UserAdminUpdate(role="owner")


def test_tenant_user_update_supports_profile_and_password_changes() -> None:
    update = UserAdminUpdate(
        username="alice-new",
        email="alice-new@example.com",
        display_name="Alice",
        password="new-password",
    )
    assert update.username == "alice-new"
    assert update.display_name == "Alice"
    assert update.password == "new-password"


def test_tenant_member_assignment_requires_users() -> None:
    with pytest.raises(ValidationError):
        TenantMemberAssign(user_ids=[])


@pytest.mark.parametrize("has_active_profile", [True, False])
async def test_user_list_uses_only_active_tenant_profile(has_active_profile):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=[User.__table__, UserProfile.__table__, TenantMembership.__table__],
                )
            )
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            active_tenant, other_tenant = uuid4(), uuid4()
            user = User(
                id=uuid4(), username="alice", email="alice@example.com",
                password_hash="test-only", tenant_id=active_tenant,
            )
            db.add(user)
            db.add_all([
                TenantMembership(user_id=user.id, tenant_id=tenant)
                for tenant in [active_tenant, other_tenant]
            ])
            db.add(UserProfile(
                user_id=user.id, tenant_id=other_tenant, display_name="Other tenant",
            ))
            if has_active_profile:
                db.add(UserProfile(
                    user_id=user.id, tenant_id=active_tenant, display_name="Active tenant",
                ))
            await db.commit()

            users = await list_users(SimpleNamespace(role="superadmin"), db)

            assert len(users) == 1
            assert users[0]["id"] == user.id
            assert users[0]["display_name"] == ("Active tenant" if has_active_profile else None)
            assert set(users[0]["tenant_ids"]) == {active_tenant, other_tenant}
    finally:
        await engine.dispose()
