"""User-facing management of persistent cloud browser profiles."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, select

from agent_platform.auth.dependencies import CurrentUser, DbSession
from agent_platform.cloud_browser.profiles import (
    delete_node_profile,
    owned_profile,
    persistence_available,
    require_persistent_storage,
)
from agent_platform.db.models import CloudBrowserProfile, CloudBrowserSession, User

router = APIRouter(prefix="/api/cloud-browser/profiles", tags=["cloud-browser"])

MAX_PROFILES_PER_TENANT_USER = 5


class NewProfile(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class Profile(BaseModel):
    id: UUID
    name: str
    status: str
    created_at: datetime


class ProfileList(BaseModel):
    persistence_available: bool
    profiles: list[Profile]


def _describe(row: CloudBrowserProfile) -> Profile:
    return Profile(id=row.id, name=row.name, status=row.status, created_at=row.created_at)


@router.get("")
async def list_profiles(user: CurrentUser, db: DbSession) -> ProfileList:
    rows = await db.scalars(select(CloudBrowserProfile).where(
        CloudBrowserProfile.tenant_id == user.tenant_id,
        CloudBrowserProfile.user_id == user.id,
        CloudBrowserProfile.status != "deleted",
    ).order_by(CloudBrowserProfile.created_at, CloudBrowserProfile.id))
    return ProfileList(persistence_available=await persistence_available(), profiles=[
        _describe(row) for row in rows
    ])


@router.post("", status_code=201)
async def create_profile(body: NewProfile, user: CurrentUser, db: DbSession) -> Profile:
    await require_persistent_storage()
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    count = await db.scalar(select(func.count()).select_from(CloudBrowserProfile).where(
        CloudBrowserProfile.tenant_id == user.tenant_id,
        CloudBrowserProfile.user_id == user.id,
        CloudBrowserProfile.is_default.is_(False),
        CloudBrowserProfile.status != "deleted",
    ))
    if count is not None and count >= MAX_PROFILES_PER_TENANT_USER:
        raise HTTPException(409, {"code": "cloud_browser_profile_quota_exceeded"})
    row = CloudBrowserProfile(tenant_id=user.tenant_id, user_id=user.id, name=body.name, status="active")
    db.add(row)
    await db.flush()
    return _describe(row)


@router.delete("/{profile_id}", status_code=204)
async def delete_profile(profile_id: UUID, user: CurrentUser, db: DbSession) -> Response:
    from agent_platform.cloud_browser.service import current_node_id, stop

    tenant_id, user_id = user.tenant_id, user.id
    node_id = await current_node_id()
    row = await owned_profile(db, profile_id, tenant_id, user_id)
    if row.status == "deleted":
        return Response(status_code=204)
    row.status = "deleting"
    # Commit revocation before taking any session locks or contacting the node.
    await db.commit()

    attached = await db.scalars(select(CloudBrowserSession.id).where(
        CloudBrowserSession.profile_id == profile_id,
        CloudBrowserSession.tenant_id == tenant_id,
        CloudBrowserSession.user_id == user_id,
        CloudBrowserSession.status != "closed",
        CloudBrowserSession.node_id == node_id,
    ))
    for session_id in attached:
        await stop(session_id, user_id, reason="profile_revoked", check_access=False)

    row = await owned_profile(db, profile_id, tenant_id, user_id)
    if row.status != "deleted":
        if await db.scalar(select(CloudBrowserSession.id).where(
            CloudBrowserSession.profile_id == profile_id,
            CloudBrowserSession.tenant_id == tenant_id,
            CloudBrowserSession.user_id == user_id,
            CloudBrowserSession.status != "closed",
        )):
            raise HTTPException(503, {"code": "cloud_browser_profile_cleanup_pending"})
        await delete_node_profile(profile_id, tenant_id, user_id)
        row.status = "deleted"
    return Response(status_code=204)
