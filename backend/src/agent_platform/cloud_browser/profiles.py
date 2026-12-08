"""Manage persistent cloud browser identities within one tenant."""

from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError, get_runtime
from agent_platform.db.models import CloudBrowserProfile

PROFILE_STORAGE_UNAVAILABLE = "cloud_browser_profile_storage_unavailable"


def persistent_storage_unavailable() -> HTTPException:
    return HTTPException(503, {"code": PROFILE_STORAGE_UNAVAILABLE})


async def _node_profile_request(
    method: str, path: str, *, scope: dict[str, str] | None = None,
) -> dict:
    runtime = get_runtime()
    try:
        runtime._check()
        if method == "POST":
            await runtime.node_id()
        async with httpx.AsyncClient(
            base_url=runtime.base_url,
            headers=runtime._headers(),
            trust_env=False,
            timeout=httpx.Timeout(10, connect=3),
        ) as client:
            response = await client.request(method, path, json=scope)
            response.raise_for_status()
            data = response.json()
    except (CloudBrowserRuntimeError, httpx.HTTPError, ValueError) as exc:
        raise persistent_storage_unavailable() from exc
    if not isinstance(data, dict):
        raise persistent_storage_unavailable()
    return data


async def persistence_available() -> bool:
    try:
        data = await _node_profile_request("GET", "/profiles/capability")
    except HTTPException:
        return False
    return data.get("persistence_available") is True


async def require_persistent_storage() -> None:
    if not await persistence_available():
        raise persistent_storage_unavailable()


async def owned_profile(
    db: AsyncSession, profile_id: UUID, tenant_id: UUID, user_id: UUID,
) -> CloudBrowserProfile:
    row = await db.scalar(select(CloudBrowserProfile).where(
        CloudBrowserProfile.id == profile_id,
        CloudBrowserProfile.tenant_id == tenant_id,
        CloudBrowserProfile.user_id == user_id,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, {"code": "cloud_browser_profile_not_found"})
    return row


async def require_profile(
    db: AsyncSession, profile_id: UUID, tenant_id: UUID, user_id: UUID,
) -> CloudBrowserProfile:
    row = await owned_profile(db, profile_id, tenant_id, user_id)
    if row.status != "active":
        raise HTTPException(409, {"code": "cloud_browser_profile_revoked"})
    await require_persistent_storage()
    return row


async def default_profile(db: AsyncSession, tenant_id: UUID, user_id: UUID) -> CloudBrowserProfile:
    """Resolve the default identity while the caller holds the user's reservation lock."""
    row = await db.scalar(select(CloudBrowserProfile).where(
        CloudBrowserProfile.tenant_id == tenant_id,
        CloudBrowserProfile.user_id == user_id,
        CloudBrowserProfile.is_default,
        CloudBrowserProfile.status != "deleted",
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        row = CloudBrowserProfile(
            tenant_id=tenant_id, user_id=user_id, name="默认浏览器身份", status="active", is_default=True,
        )
        db.add(row)
        await db.flush()
    if row.status != "active":
        raise HTTPException(409, {"code": "cloud_browser_profile_revoked"})
    return row


async def delete_node_profile(profile_id: UUID, tenant_id: UUID, user_id: UUID) -> None:
    await _node_profile_request(
        "POST", f"/profiles/{profile_id}/delete",
        scope={"tenant_id": str(tenant_id), "user_id": str(user_id)},
    )
