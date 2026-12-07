"""Cloud profile ownership and storage capability checks."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from agent_platform.cloud_browser import profiles
from agent_platform.db.models import CloudBrowserProfile


@pytest.mark.asyncio
async def test_profile_selection_checks_owner_and_revocation(monkeypatch):
    capability = AsyncMock(return_value=True)
    monkeypatch.setattr(profiles, "persistence_available", capability)
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(CloudBrowserProfile.__table__.create)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            row = CloudBrowserProfile(
                id=uuid4(), tenant_id=uuid4(), user_id=uuid4(), name="test profile", status="active"
            )
            db.add(row)
            await db.commit()
            for tenant, user in ((uuid4(), row.user_id), (row.tenant_id, uuid4())):
                with pytest.raises(HTTPException) as hidden:
                    await profiles.require_profile(db, row.id, tenant, user)
                assert hidden.value.status_code == 404
            capability.assert_not_awaited()

            owned = await profiles.require_profile(db, row.id, row.tenant_id, row.user_id)
            assert owned is row

            capability.return_value = False
            with pytest.raises(HTTPException) as unavailable:
                await profiles.require_profile(db, row.id, row.tenant_id, row.user_id)
            assert unavailable.value.status_code == 503

            row.status = "deleting"
            await db.flush()
            with pytest.raises(HTTPException) as revoked:
                await profiles.require_profile(db, row.id, row.tenant_id, row.user_id)
            assert revoked.value.status_code == 409
    finally:
        await engine.dispose()
