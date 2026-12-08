"""Start and transfer a user-controlled Chromium without a synthetic chat turn."""

import asyncio
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.browser.service import private_chat_scope
from agent_platform.cloud_browser import service, viewer
from agent_platform.cloud_browser.models import CloudBrowserSession
from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError
from agent_platform.db.models import ChatRun


def standalone(row: CloudBrowserSession) -> bool:
    return row.run_id is None and row.handoff_id is None and row.bound_at is not None


async def open_browser(db: AsyncSession, chat_id: UUID, user_id: UUID, request_id: UUID) -> dict:
    runtime = service.get_runtime()
    if not runtime.enabled:
        raise HTTPException(404, {"code": "cloud_browser_disabled"})
    node_id = await service.current_node_id()

    chat = await service._locked_chat(db, chat_id, user_id)
    await service._chat_tenant(db, chat, user_id)
    await private_chat_scope(db, chat, user_id)
    row = await db.scalar(select(CloudBrowserSession).where(
        CloudBrowserSession.chat_session_id == chat_id, CloudBrowserSession.user_id == user_id,
        CloudBrowserSession.status != "closed",
    ).execution_options(populate_existing=True))
    if row is None:
        row = await service.reserve(db, user_id, chat_id, request_id, ["*"], None)
    service.require_current_node(row, node_id)
    row = await service.owned_session(db, row.id, user_id, lock=True)
    if service.expired(row.expires_at) and row.status not in {"closed", "closing"}:
        session_id, old_epoch = row.id, row.control_epoch
        await db.commit()
        result = await service.stop(
            session_id, user_id, reason="expired", expected_epoch=old_epoch, only_if_expired=True,
        )
        if result["status"] != "closed":
            return result
        return await open_browser(db, chat_id, user_id, request_id)

    starting = row.status == "reserved" and row.run_id is None
    if starting and row.profile_id is None:
        same_request = row.request_id == request_id
        row.status, row.reason = "closed", "legacy_reservation_replaced"
        row.control_epoch += 1
        await db.commit()
        if same_request:
            raise HTTPException(409, {"code": "cloud_browser_reservation_replaced"})
        return await open_browser(db, chat_id, user_id, request_id)
    if row.status == "preview":
        run = await db.get(ChatRun, row.run_id, populate_existing=True)
        if run is None or run.status != "completed" or run.stop_requested:
            return await service.describe(db, row)
    elif not starting:
        return await service.describe(db, row)

    session_id, old_epoch = row.id, row.control_epoch
    epoch = old_epoch + 1
    origins, profile_id, tenant_id = list(row.origins), row.profile_id, row.tenant_id
    row.status, row.control, row.control_epoch = "starting", "pausing", epoch
    row.run_id, row.handoff_id, row.reason, row.current_origin = None, None, None, None
    row.bound_at = row.bound_at or service.now()
    chat.browser_private = True
    row.expires_at = service.deadline(row, service.TRANSITION_TTL)
    await db.commit()

    try:
        if starting:
            identity = {"tenant_id": str(tenant_id), "user_id": str(user_id)} if profile_id else {}
            result = await runtime.ensure(
                str(session_id), old_epoch, origins, str(profile_id) if profile_id else None, **identity,
            )
            if result.get("status") != "ready" or result.get("epoch") != old_epoch:
                raise CloudBrowserRuntimeError("cloud_browser_start_unconfirmed")
        await viewer.revoke(session_id, old_epoch)
        await service._ack_control(runtime, session_id, epoch, "human")
        async with service.user_db(user_id) as live_db:
            row = await service.owned_session(live_db, session_id, user_id, lock=True)
            if (
                row.status != "starting" or row.control_epoch != epoch or row.control != "pausing"
                or service.expired(row.expires_at)
            ):
                raise await service._epoch_conflict(live_db, row)
            row.status, row.control = "ready", "human"
            row.expires_at = service.deadline(row, service.HANDOFF_TTL)
            result = await service.describe(live_db, row)
            await live_db.commit()
            return result
    except (Exception, asyncio.CancelledError) as error:
        await service.stop(session_id, user_id, reason="manual_start_failed", check_access=False, expected_epoch=epoch)
        if isinstance(error, CloudBrowserRuntimeError):
            raise service.unavailable(error) from error
        raise


async def activate_run(run: ChatRun) -> None:
    """The run is durable before fencing its writer. Hold the browser lock through the node acknowledgement."""
    session_id = UUID(run.request["cloud_browser_session_id"])
    user_id = run.user_id
    runtime = service.get_runtime()
    async with service.user_db(user_id) as db:
        row = await service.owned_session(db, session_id, user_id, lock=True)
        if row.run_id != run.id or row.control != "resuming" or row.status != "ready":
            raise await service._epoch_conflict(db, row)
        active_run = await db.get(ChatRun, run.id, populate_existing=True)
        if active_run is None or active_run.status != "running" or active_run.stop_requested:
            raise HTTPException(409, "聊天任务已停止")
        if service.expired(row.expires_at):
            raise await service._epoch_conflict(db, row)

        epoch = row.control_epoch
        try:
            await viewer.revoke(session_id, epoch - 1)
            await service._ack_control(runtime, session_id, epoch, "agent")
        except (Exception, asyncio.CancelledError) as error:
            await restore_control(db, row)
            if isinstance(error, CloudBrowserRuntimeError):
                raise service.unavailable(error) from error
            raise

        row.control = "agent"
        row.expires_at = service.deadline(row, service.IDLE_TTL)
        await db.commit()


async def restore_control(db: AsyncSession, row: CloudBrowserSession) -> None:
    """Recover a failed or unstarted manual transfer while holding its browser lock."""
    session_id, user_id, epoch = row.id, row.user_id, row.control_epoch
    runtime = service.get_runtime()
    await service._revoke_grant(db, row.run_id)
    row.run_id = None
    try:
        await viewer.revoke(session_id, epoch - 1)
        state = await runtime.health(str(session_id))
        node_epoch = state.get("epoch")
        if state.get("status") != "ready" or node_epoch not in {epoch - 1, epoch}:
            raise CloudBrowserRuntimeError("cloud_browser_control_unconfirmed")
        recovery_epoch = node_epoch + 1
        await service._ack_control(runtime, session_id, recovery_epoch, "human")
        row.control, row.control_epoch = "human", recovery_epoch
        row.expires_at = service.deadline(row, service.HANDOFF_TTL)
        await db.commit()
    except (Exception, asyncio.CancelledError) as error:
        await db.rollback()
        await service.stop(
            session_id, user_id, reason="manual_transfer_failed", check_access=False, expected_epoch=epoch,
        )
        if isinstance(error, asyncio.CancelledError):
            raise
