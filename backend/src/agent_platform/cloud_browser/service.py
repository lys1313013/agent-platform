"""Durable cloud browser ownership, control transitions and command dispatch."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.browser.security import origin
from agent_platform.cloud_browser.models import (
    CloudBrowserCommand,
    CloudBrowserHandoff,
    CloudBrowserRunGrant,
    CloudBrowserSession,
)
from agent_platform.cloud_browser.runtime import (
    CloudBrowserRuntime,
    CloudBrowserRuntimeError,
    get_runtime,
)
from agent_platform.core.execution_scope import ExecutionAccessError, require_agent_tenant
from agent_platform.db.connection import get_session_factory, set_db_user
from agent_platform.db.models import Agent, ChatRun, CloudBrowserProfile, Session

RESERVATION_TTL = timedelta(minutes=5)
IDLE_TTL = timedelta(minutes=15)
HANDOFF_TTL = timedelta(hours=2)
TRANSITION_TTL = timedelta(minutes=2)
ABSOLUTE_TTL = timedelta(hours=4)
MAX_ACTIVE_SESSIONS = 1
HELP_REASONS = frozenset({"login", "verification", "payment", "site_authorization", "other"})
COMMANDS = frozenset({"open", "navigate", "observe", "interact", "screenshot", "tabs", "request_help", "close"})


def now() -> datetime:
    return datetime.now(UTC)


def expired(value: datetime) -> bool:
    return value.replace(tzinfo=UTC) <= now()


def deadline(session: CloudBrowserSession, ttl: timedelta) -> datetime:
    current = now()
    return min(current + ttl, (session.bound_at or current).replace(tzinfo=UTC) + ABSOLUTE_TTL)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def normalize_origins(origins: list[str]) -> list[str]:
    if origins == ["*"]:
        return origins
    if not origins or "*" in origins or len(origins) > 10:
        raise HTTPException(422, "请授权 1 至 10 个指定网站，或明确选择访问公开网站")
    normalized = sorted({origin(item) for item in origins})
    if any(len(entry) > 512 for entry in normalized):
        raise HTTPException(422, "站点地址过长")
    return normalized


def missing() -> HTTPException:
    return HTTPException(404, "云浏览器会话不存在")


def unavailable(error: CloudBrowserRuntimeError) -> HTTPException:
    return HTTPException(error.status_code, {"code": error.code})


async def current_node_id() -> UUID:
    try:
        return await get_runtime().node_id()
    except CloudBrowserRuntimeError as error:
        raise unavailable(error) from error


def require_current_node(session: CloudBrowserSession, node_id: UUID) -> None:
    if session.status != "closed" and session.node_id != node_id:
        raise HTTPException(409, {"code": "cloud_browser_other_node"})


@asynccontextmanager
async def user_db(user_id: UUID) -> AsyncIterator[AsyncSession]:
    async with get_session_factory()() as db:
        await set_db_user(db, user_id)
        yield db


async def _load(db: AsyncSession, session_id: UUID, user_id: UUID, *, lock: bool = False) -> CloudBrowserSession:
    node_id = await current_node_id()
    stmt = select(CloudBrowserSession).where(
        CloudBrowserSession.id == session_id, CloudBrowserSession.user_id == user_id,
        or_(CloudBrowserSession.node_id == node_id, CloudBrowserSession.status == "closed"),
    )
    if lock:
        stmt = stmt.with_for_update()
    row = await db.scalar(stmt.execution_options(populate_existing=True))
    if row is None:
        raise missing()
    return row


async def _chat_tenant(db: AsyncSession, chat: Session, user_id: UUID, *, tool: str | None = None) -> UUID:
    if chat.user_id != user_id or chat.agent_id is None or chat.source not in {"chat", "pet"}:
        raise HTTPException(403, "云浏览器仅支持绑定智能体的 Web 聊天")
    try:
        tenant_id = await require_agent_tenant(db, user_id, chat.agent_id)
    except ExecutionAccessError as error:
        raise HTTPException(403, str(error)) from error
    tools = await db.scalar(select(Agent.enabled_tools).where(Agent.id == chat.agent_id))
    if "cloud_browser_open" not in (tools or []) or (tool and tool not in (tools or [])):
        raise HTTPException(403, "智能体未获准使用此云浏览器工具")
    return tenant_id


async def validate_access(db: AsyncSession, session: CloudBrowserSession, *, tool: str | None = None) -> None:
    chat = await db.get(Session, session.chat_session_id)
    if chat is None or chat.agent_id != session.agent_id:
        raise missing()
    if await _chat_tenant(db, chat, session.user_id, tool=tool) != session.tenant_id:
        raise missing()
    if session.profile_id and not await db.scalar(select(CloudBrowserProfile.id).where(
        CloudBrowserProfile.id == session.profile_id, CloudBrowserProfile.user_id == session.user_id,
        CloudBrowserProfile.tenant_id == session.tenant_id, CloudBrowserProfile.status == "active",
    )):
        raise HTTPException(403, {"code": "cloud_browser_profile_revoked"})


async def owned_session(
    db: AsyncSession, session_id: UUID, user_id: UUID, *, lock: bool = False
) -> CloudBrowserSession:
    session = await _load(db, session_id, user_id, lock=lock)
    await validate_access(db, session)
    return session


async def describe(db: AsyncSession, session: CloudBrowserSession) -> dict:
    from agent_platform.cloud_browser.manual import standalone

    manual = standalone(session)
    handoff = await db.get(CloudBrowserHandoff, session.handoff_id) if session.handoff_id else None
    actions = []
    if session.status == "preview" and not expired(session.expires_at):
        actions.append("stop")
        if session.control == "agent":
            actions.append("view")
    if session.status in {"reserved", "starting", "ready"} and not expired(session.expires_at):
        actions.append("stop")
        if session.origins != ["*"]:
            actions.append("origins")
    if session.status == "ready" and not expired(session.expires_at):
        if not manual and session.control in {"agent", "waiting_user", "human"}:
            actions.append("takeover")
        if session.control == "agent":
            actions.append("view")
        if session.control == "human":
            actions.append("control")
        if not manual and session.control in {"human", "waiting_user"}:
            actions.append("return")
    return {
        "id": str(session.id),
        "session_id": str(session.id),
        "chat_session_id": str(session.chat_session_id),
        "standalone": manual,
        "status": session.status,
        "control": session.control,
        "control_epoch": session.control_epoch,
        "handoff_id": str(session.handoff_id) if session.handoff_id else None,
        "expires_at": session.expires_at.isoformat(),
        "continuation_run_id": str(handoff.continuation_run_id) if handoff and handoff.continuation_run_id else None,
        "requires_review": bool(handoff and handoff.requires_review and handoff.reviewed_at is None),
        "allowed_actions": actions,
        "reason": session.reason,
        "origins": session.origins,
        "origin": session.current_origin,
        "profile_snapshot_status": session.profile_snapshot_status,
    }


async def _locked_chat(db: AsyncSession, chat_id: UUID, user_id: UUID) -> Session:
    row = await db.scalar(select(Session).where(
        Session.id == chat_id, Session.user_id == user_id
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise missing()
    return row


async def reserve(
    db: AsyncSession, user_id: UUID, chat_id: UUID, request_id: UUID, origins: list[str], profile_id: UUID | None,
    *, replace_preview: bool = True,
) -> CloudBrowserSession:
    from agent_platform.cloud_browser.profiles import (
        default_profile,
        require_persistent_storage,
        require_profile,
    )
    from agent_platform.db.models import User

    if not get_runtime().enabled:
        raise HTTPException(404, {"code": "cloud_browser_disabled"})
    node_id = await current_node_id()
    origins = normalize_origins(origins)
    chat = await _locked_chat(db, chat_id, user_id)
    tenant_id = await _chat_tenant(db, chat, user_id)
    # Keep the submitted parameters as the retry key, including old reservations
    # created before omitted profile_id selected the persistent default.
    fingerprint = digest({"origins": origins, "profile_id": str(profile_id) if profile_id else None})
    matches = select(CloudBrowserSession).where(
        CloudBrowserSession.user_id == user_id, CloudBrowserSession.chat_session_id == chat.id,
    ).execution_options(populate_existing=True)
    prior = await db.scalar(matches.where(
        CloudBrowserSession.tenant_id == tenant_id, CloudBrowserSession.request_id == request_id,
    ))
    if prior:
        require_current_node(prior, node_id)
        if prior.request_digest != fingerprint:
            raise HTTPException(409, "请求标识已用于不同的云浏览器参数")
        return prior
    # Serialize per-user quota checks across distinct chat sessions.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    if profile_id is not None:
        profile = await require_profile(db, profile_id, tenant_id, user_id)
    else:
        await require_persistent_storage()
        profile = await default_profile(db, tenant_id, user_id)
    active_status = CloudBrowserSession.status != "closed"
    active = await db.scalar(matches.where(active_status).with_for_update())
    if active:
        require_current_node(active, node_id)
    if active and active.status == "reserved" and expired(active.expires_at):
        active.status, active.reason = "closed", "expired"
        await db.flush()
        active = None
    if replace_preview and (active is None or active.status == "preview"):
        previous = await db.scalar(select(CloudBrowserSession).where(
            CloudBrowserSession.user_id == user_id, CloudBrowserSession.tenant_id == tenant_id,
            CloudBrowserSession.status == "preview",
            CloudBrowserSession.node_id == node_id,
            CloudBrowserSession.run_id.in_(select(ChatRun.id).where(
                ChatRun.user_id == user_id, ChatRun.status == "completed", ChatRun.stop_requested.is_(False),
            )),
        ).with_for_update().execution_options(populate_existing=True))
        if previous is not None:
            previous_id, epoch = previous.id, previous.control_epoch
            # Release the chat, quota and browser locks before waiting for
            # snapshot/worker teardown in stop's independent transactions.
            await db.commit()
            await stop(
                previous_id, user_id, reason="preview_replaced", check_access=False,
                expected_epoch=epoch, expected_status="preview",
            )
            return await reserve(
                db, user_id, chat_id, request_id, origins, profile_id, replace_preview=False,
            )
    if active:
        raise HTTPException(409, {"code": "cloud_browser_session_active", "session": await describe(db, active)})
    if await db.scalar(select(CloudBrowserSession.id).where(
        CloudBrowserSession.profile_id == profile.id,
        CloudBrowserSession.user_id == user_id,
        CloudBrowserSession.tenant_id == tenant_id,
        active_status,
    )):
        raise HTTPException(409, {"code": "cloud_browser_profile_in_use"})
    total = await db.scalar(select(func.count()).select_from(CloudBrowserSession).where(
        CloudBrowserSession.user_id == user_id, CloudBrowserSession.tenant_id == tenant_id, active_status,
    ))
    if total is not None and total >= MAX_ACTIVE_SESSIONS:
        raise HTTPException(429, {"code": "cloud_browser_quota_exceeded"})
    session = CloudBrowserSession(
        id=uuid4(), user_id=user_id, tenant_id=tenant_id, agent_id=chat.agent_id, chat_session_id=chat.id,
        node_id=node_id,
        request_id=request_id, request_digest=fingerprint, origins=origins, profile_id=profile.id,
        status="reserved", control="agent", control_epoch=1, expires_at=now() + RESERVATION_TTL,
    )
    db.add(session)
    await db.flush()
    return session


async def current(db: AsyncSession, chat_id: UUID, user_id: UUID) -> dict | None:
    node_id = await current_node_id()
    matches = select(CloudBrowserSession).where(
        CloudBrowserSession.chat_session_id == chat_id, CloudBrowserSession.user_id == user_id,
        or_(CloudBrowserSession.node_id == node_id, CloudBrowserSession.status == "closed"),
    )
    session = await db.scalar(matches.order_by(
        (CloudBrowserSession.status == "closed"), CloudBrowserSession.created_at.desc()
    ).limit(1).execution_options(populate_existing=True))
    if session is None:
        return None
    await validate_access(db, session)
    return await describe(db, session)


async def reject_pending_handoff(
    db: AsyncSession, chat_id: UUID, user_id: UUID, *, handoff_id: UUID | None = None,
) -> None:
    session = await db.scalar(select(CloudBrowserSession).where(
        CloudBrowserSession.chat_session_id == chat_id, CloudBrowserSession.user_id == user_id,
        CloudBrowserSession.status != "closed", CloudBrowserSession.control != "agent",
        CloudBrowserSession.handoff_id.is_not(None),
    ).with_for_update())
    if session and (handoff_id is None or session.handoff_id != handoff_id):
        raise HTTPException(409, {"code": "cloud_browser_handoff_pending", "session": await describe(db, session)})


def _grant(db: AsyncSession, session: CloudBrowserSession, run: ChatRun) -> None:
    session.run_id = run.id
    session.expires_at = deadline(session, IDLE_TTL)
    db.add(CloudBrowserRunGrant(
        run_id=run.id, session_id=session.id, user_id=session.user_id,
        tenant_id=session.tenant_id, expires_at=deadline(session, ABSOLUTE_TTL),
    ))


async def bind_run(
    db: AsyncSession, session_id: UUID, chat_session: Session, run: ChatRun,
) -> CloudBrowserSession:
    from agent_platform.cloud_browser.manual import standalone

    row = await owned_session(db, session_id, run.user_id, lock=True)
    if row.chat_session_id != chat_session.id or row.chat_session_id != run.session_id:
        raise missing()
    if run.request.get("_execution_tenant_id") != str(row.tenant_id):
        raise HTTPException(403, "云浏览器和聊天运行的租户不一致")
    manual = standalone(row) and row.status == "ready" and row.control == "human"
    reserved = row.status == "reserved" and row.bound_at is None
    if expired(row.expires_at) or not (manual or reserved):
        raise HTTPException(409, "云浏览器会话未就绪或已失效")
    row.bound_at = row.bound_at or now()
    _grant(db, row, run)
    if manual:
        row.control = "resuming"
        row.control_epoch += 1
        row.current_origin = None
        row.expires_at = deadline(row, TRANSITION_TTL)
        run.request = {**run.request, "_cloud_browser_from_manual": True}
    chat_session.browser_private = True
    await db.flush()
    return row


async def validate_run(
    db: AsyncSession, session_id: UUID, run_id: UUID, user_id: UUID, tool: str | None = None,
    *, lock: bool = False,
) -> CloudBrowserSession:
    row = await _load(db, session_id, user_id, lock=lock)
    await validate_access(db, row, tool=tool)
    grant = await db.get(CloudBrowserRunGrant, run_id)
    run = await db.get(ChatRun, run_id, populate_existing=True)
    if (
        row.run_id != run_id or grant is None or grant.revoked_at or expired(grant.expires_at)
        or grant.session_id != row.id or grant.user_id != user_id or grant.tenant_id != row.tenant_id
        or run is None or run.user_id != user_id or run.session_id != row.chat_session_id
        or run.status != "running" or run.stop_requested
    ):
        raise HTTPException(403, "本次运行的云浏览器授权已失效")
    if (
        row.status not in {"reserved", "starting", "ready"} or row.control != "agent"
        or expired(row.expires_at)
    ):
        raise HTTPException(409, "云浏览器已暂停或停止")
    return row


async def _fail_command(
    session_id: UUID, user_id: UUID, request_id: str, *, unknown: bool,
) -> None:
    async with user_db(user_id) as db:
        receipt = await db.get(CloudBrowserCommand, (session_id, request_id), with_for_update=True)
        if receipt and receipt.state == "dispatched":
            receipt.state = "unknown" if unknown else "failed"
            await db.commit()


async def command(
    session_id: UUID, run_id: UUID, user_id: UUID, operation: str, payload: dict,
    request_id: str,
) -> dict:
    if operation not in COMMANDS:
        raise HTTPException(422, "不支持的云浏览器操作")
    request_id = str(request_id)
    if not 1 <= len(request_id) <= 128 or request_id.startswith("control:"):
        raise HTTPException(422, "无效的云浏览器操作标识")
    if operation == "request_help":
        reason = payload.get("reason")
        reason = reason if isinstance(reason, str) and reason in HELP_REASONS else "other"
        async with user_db(user_id) as db:
            row = await validate_run(db, session_id, run_id, user_id, "cloud_browser_request_help")
            epoch = row.control_epoch
        return await takeover(session_id, user_id, request_id, epoch, reason=reason, requested_by_run=run_id)
    if operation == "close":
        async with user_db(user_id) as db:
            await validate_run(db, session_id, run_id, user_id, "cloud_browser_close")
        return await stop(session_id, user_id, reason="tool_closed", expected_run=run_id)
    writes = operation in {"interact", "navigate"} or (operation == "tabs" and bool(payload.get("tab_id")))
    fingerprint = digest({"operation": operation, "payload": payload})
    async with user_db(user_id) as db:
        row = await validate_run(db, session_id, run_id, user_id, f"cloud_browser_{operation}", lock=True)
        if operation == "navigate":
            destination = origin(payload.get("url", ""))
            if row.origins != ["*"] and destination not in row.origins:
                raise HTTPException(403, {"code": "origin_not_allowed"})
        prior = await db.get(CloudBrowserCommand, (session_id, request_id))
        if prior:
            if prior.digest != fingerprint or prior.run_id != run_id:
                raise HTTPException(409, {"code": "cloud_browser_command_conflict"})
            if prior.state == "succeeded" and prior.result is not None:
                return prior.result
            raise HTTPException(409, {"code": f"cloud_browser_command_{prior.state}"})
        unknown = await db.scalar(select(CloudBrowserCommand.request_id).where(
            CloudBrowserCommand.session_id == row.id, CloudBrowserCommand.run_id == run_id,
            CloudBrowserCommand.state == "unknown",
        ).limit(1))
        if unknown and writes:
            raise HTTPException(409, {"code": "cloud_browser_user_review_required"})
        dispatched = await db.scalar(select(CloudBrowserCommand.request_id).where(
            CloudBrowserCommand.session_id == row.id, CloudBrowserCommand.run_id == run_id,
            CloudBrowserCommand.state == "dispatched", CloudBrowserCommand.operation.in_(COMMANDS),
        ).limit(1))
        if dispatched:
            raise HTTPException(409, {"code": "cloud_browser_command_in_progress"})
        starting = row.status == "reserved" and operation == "open"
        if not starting and row.status != "ready":
            raise HTTPException(409, {"code": "cloud_browser_not_ready"})
        if starting:
            row.status = "starting"
        epoch = row.control_epoch
        origins = list(row.origins)
        profile_id = row.profile_id
        tenant_id = row.tenant_id
        row.expires_at = deadline(row, IDLE_TTL)
        db.add(CloudBrowserCommand(
            session_id=session_id, request_id=request_id, user_id=user_id, run_id=run_id,
            epoch=epoch, operation=operation, digest=fingerprint, state="dispatched",
        ))
        await db.commit()

    runtime = get_runtime()
    try:
        if starting:
            identity = {"tenant_id": str(tenant_id), "user_id": str(user_id)} if profile_id else {}
            ready = await runtime.ensure(
                str(session_id), epoch, origins, str(profile_id) if profile_id else None, **identity,
            )
            if ready.get("status") != "ready" or ready.get("epoch") != epoch:
                raise CloudBrowserRuntimeError("cloud_browser_start_unconfirmed")
            async with user_db(user_id) as db:
                row = await validate_run(db, session_id, run_id, user_id, f"cloud_browser_{operation}", lock=True)
                if row.control_epoch != epoch or row.status != "starting":
                    raise HTTPException(409, "云浏览器控制权已变更")
                row.status = "ready"
                await db.commit()
        result = await runtime.command(str(session_id), epoch, operation, payload, request_id)
    except CloudBrowserRuntimeError as error:
        uncertain = writes and (
            error.status_code >= 500 or error.code in {"outcome_unknown", "control_transition"}
        )
        await _fail_command(session_id, user_id, request_id, unknown=uncertain)
        if uncertain:
            raise HTTPException(409, {"code": "outcome_unknown"}) from error
        raise unavailable(error) from error
    except (asyncio.CancelledError, HTTPException):
        await _fail_command(session_id, user_id, request_id, unknown=writes)
        raise

    async with user_db(user_id) as db:
        # Recheck the grant, stop flag, object access and selected tool before
        # exposing any result to the model, even after the node has replied.
        try:
            row = await validate_run(db, session_id, run_id, user_id, f"cloud_browser_{operation}", lock=True)
        except HTTPException:
            await db.rollback()
            await _fail_command(session_id, user_id, request_id, unknown=writes)
            raise
        receipt = await db.get(CloudBrowserCommand, (session_id, request_id), with_for_update=True)
        if row.control_epoch != epoch or row.status != "ready" or not receipt or receipt.state != "dispatched":
            if receipt and receipt.state == "dispatched":
                receipt.state = "unknown" if writes else "failed"
                await db.commit()
            raise HTTPException(409, "云浏览器控制权已变更")
        row.expires_at = deadline(row, IDLE_TTL)
        receipt.state = "succeeded"
        destination = result.get("url")
        if operation == "navigate":
            row.current_origin = None
        if isinstance(destination, str) and destination.startswith(("http://", "https://")):
            try:
                row.current_origin = origin(destination)
            except HTTPException:
                row.current_origin = None
        # Do not persist page text, screenshots, element handles, or input values.
        if writes:
            receipt.result = {"status": "ok", "replayed": True}
        await db.commit()
        return result


async def _revoke_grant(db: AsyncSession, run_id: UUID | None) -> None:
    if run_id is not None:
        await db.execute(update(CloudBrowserRunGrant).where(
            CloudBrowserRunGrant.run_id == run_id, CloudBrowserRunGrant.revoked_at.is_(None),
        ).values(revoked_at=now()))


async def _unknown_commands(db: AsyncSession, row: CloudBrowserSession) -> bool:
    await db.execute(update(CloudBrowserCommand).where(
        CloudBrowserCommand.session_id == row.id,
        CloudBrowserCommand.run_id == row.run_id,
        CloudBrowserCommand.state == "dispatched",
        CloudBrowserCommand.operation.in_(COMMANDS),
    ).values(state="unknown"))
    return bool(await db.scalar(select(CloudBrowserCommand.request_id).where(
        CloudBrowserCommand.session_id == row.id,
        CloudBrowserCommand.run_id == row.run_id,
        CloudBrowserCommand.operation.in_(COMMANDS),
        CloudBrowserCommand.state == "unknown",
    ).limit(1)))


async def _control_retry(
    db: AsyncSession, row: CloudBrowserSession, request_id: str, operation: str, fingerprint: str,
) -> tuple[CloudBrowserCommand, dict | None]:
    key = f"control:{request_id}"
    prior = await db.get(CloudBrowserCommand, (row.id, key))
    if prior:
        if prior.operation != operation or prior.digest != fingerprint:
            raise HTTPException(409, {"code": "cloud_browser_control_request_conflict"})
        if prior.state == "succeeded":
            if row.status != "ready":
                if operation == "takeover":
                    raise await _epoch_conflict(db, row)
                return prior, await describe(db, row)
            return prior, prior.result
        raise HTTPException(409, {
            "code": f"cloud_browser_control_{prior.state}", "session": await describe(db, row),
        })
    return CloudBrowserCommand(
        session_id=row.id, request_id=key, user_id=row.user_id, run_id=row.run_id,
        epoch=row.control_epoch, operation=operation, digest=fingerprint, state="dispatched",
    ), None


async def _epoch_conflict(db: AsyncSession, row: CloudBrowserSession) -> HTTPException:
    return HTTPException(409, {"code": "cloud_browser_epoch_conflict", "session": await describe(db, row)})


async def _check_transition(db: AsyncSession, row: CloudBrowserSession, epoch: int, control: str) -> None:
    if row.status != "ready" or row.control_epoch != epoch or row.control != control or expired(row.expires_at):
        raise await _epoch_conflict(db, row)


async def _persist_control_receipt(
    db: AsyncSession, row: CloudBrowserSession, request_id: str,
) -> dict:
    result = await describe(db, row)
    receipt = await db.get(CloudBrowserCommand, (row.id, f"control:{request_id}"))
    if receipt is not None:
        receipt.result, receipt.state = result, "succeeded"
    await db.commit()
    return result


async def _ack_control(runtime: CloudBrowserRuntime, session_id: UUID, epoch: int, mode: str) -> None:
    acknowledged = await runtime.set_control(str(session_id), epoch, mode)
    if acknowledged.get("epoch") != epoch or acknowledged.get("mode") != mode:
        raise CloudBrowserRuntimeError("cloud_browser_control_unconfirmed")


async def takeover(
    session_id: UUID, user_id: UUID, request_id: str, expected_epoch: int, *,
    reason: str = "user_requested", requested_by_run: UUID | None = None,
    recover_interrupted: bool = False,
) -> dict:
    from agent_platform.cloud_browser import viewer
    from agent_platform.core.chat_runs import interrupt_browser_run

    fingerprint = digest({"epoch": expected_epoch, "reason": reason})
    async with user_db(user_id) as db:
        row = await owned_session(db, session_id, user_id, lock=True)
        receipt, cached = await _control_retry(db, row, request_id, "takeover", fingerprint)
        if cached is not None:
            return cached
        if row.control_epoch != expected_epoch or row.status != "ready" or expired(row.expires_at):
            raise await _epoch_conflict(db, row)
        if row.control == "human" and requested_by_run is None:
            # The gateway separately enforces one connected writer.
            db.add(receipt)
            await db.flush()
            return await _persist_control_receipt(db, row, request_id)
        if row.control not in {"agent", "waiting_user"} or row.run_id is None:
            raise await _epoch_conflict(db, row)
        source_run_id = row.run_id
        fresh = row.control == "agent"
        if fresh:
            run = await db.get(ChatRun, source_run_id, with_for_update=True, populate_existing=True)
            recoverable = {"running", "interrupted"} if recover_interrupted else {"running"}
            if run is None or run.status not in recoverable or run.stop_requested:
                raise await _epoch_conflict(db, row)
        if requested_by_run is not None and (source_run_id != requested_by_run or not fresh):
            raise await _epoch_conflict(db, row)
        row.control_epoch += 1
        epoch = row.control_epoch
        row.control = "pausing"
        row.current_origin = None
        if fresh:
            handoff = CloudBrowserHandoff(
                id=uuid4(), session_id=row.id, user_id=user_id, source_run_id=source_run_id,
                epoch=epoch, reason=reason, expires_at=deadline(row, HANDOFF_TTL),
            )
            db.add(handoff)
            row.handoff_id = handoff.id
            row.reason = reason
            await _revoke_grant(db, row.run_id)
            if requested_by_run is None:
                await db.execute(update(ChatRun).where(
                    ChatRun.id == source_run_id, ChatRun.user_id == user_id, ChatRun.status == "running",
                ).values(stop_requested=True))
        row.expires_at = deadline(row, TRANSITION_TTL)
        db.add(receipt)
        await db.commit()

    try:
        await viewer.revoke(session_id, expected_epoch)
        runtime = get_runtime()
        await _ack_control(runtime, session_id, epoch, "paused")
        if fresh and requested_by_run is None:
            await interrupt_browser_run(source_run_id)
        async with user_db(user_id) as db:
            row = await owned_session(db, session_id, user_id, lock=True)
            await _check_transition(db, row, epoch, "pausing")
            handoff = await db.get(CloudBrowserHandoff, row.handoff_id)
            if handoff is None or expired(handoff.expires_at):
                raise await _epoch_conflict(db, row)
            if await _unknown_commands(db, row):
                handoff.requires_review = True
            if requested_by_run is not None:
                row.control = "waiting_user"
                row.expires_at = handoff.expires_at
                if recover_interrupted:
                    await db.execute(update(ChatRun).where(
                        ChatRun.id == source_run_id, ChatRun.user_id == user_id, ChatRun.status == "interrupted",
                    ).values(status="browser_handoff"))
                return await _persist_control_receipt(db, row, request_id)
            # A second DB commit increments the generation before creating a writer.
            row.control_epoch += 1
            human_epoch = row.control_epoch
            await db.commit()
        await _ack_control(runtime, session_id, human_epoch, "human")
        async with user_db(user_id) as db:
            row = await owned_session(db, session_id, user_id, lock=True)
            await _check_transition(db, row, human_epoch, "pausing")
            handoff = await db.get(CloudBrowserHandoff, row.handoff_id)
            if handoff is None or expired(handoff.expires_at):
                raise await _epoch_conflict(db, row)
            row.control = "human"
            row.expires_at = handoff.expires_at
            return await _persist_control_receipt(db, row, request_id)
    except (Exception, asyncio.CancelledError) as error:
        await _fail_command(session_id, user_id, f"control:{request_id}", unknown=False)
        await stop(session_id, user_id, reason="handoff_failed", check_access=False)
        if isinstance(error, CloudBrowserRuntimeError):
            raise unavailable(error) from error
        raise


async def viewer_disconnected(session_id: UUID, user_id: UUID, epoch: int) -> None:
    from agent_platform.cloud_browser.manual import standalone

    async with user_db(user_id) as db:
        row = await _load(db, session_id, user_id, lock=True)
        if row.status != "ready" or row.control_epoch != epoch or row.control != "human":
            return
        manual = standalone(row)
        previous_deadline = row.expires_at
        row.control = "pausing"
        row.control_epoch += 1
        row.expires_at = min(row.expires_at.replace(tzinfo=UTC), deadline(row, TRANSITION_TTL))
        new_epoch = row.control_epoch
        await db.commit()
    try:
        await _ack_control(get_runtime(), session_id, new_epoch, "human" if manual else "paused")
        async with user_db(user_id) as db:
            row = await _load(db, session_id, user_id, lock=True)
            await _check_transition(db, row, new_epoch, "pausing")
            if manual:
                row.control, row.expires_at = "human", previous_deadline
            else:
                await _set_waiting(db, row)
            await db.commit()
    except (Exception, asyncio.CancelledError):
        await stop(session_id, user_id, reason="viewer_disconnected", check_access=False)
        raise


async def _set_waiting(db: AsyncSession, row: CloudBrowserSession) -> None:
    handoff = await db.get(CloudBrowserHandoff, row.handoff_id)
    if handoff is None or expired(handoff.expires_at):
        raise await _epoch_conflict(db, row)
    row.control = "waiting_user"
    row.expires_at = handoff.expires_at


async def _restore_waiting(session_id: UUID, user_id: UUID, epoch: int) -> None:
    runtime = get_runtime()
    node = await runtime.health(str(session_id))
    node_epoch = node.get("epoch")
    node_mode = node.get("mode")
    async with user_db(user_id) as db:
        row = await _load(db, session_id, user_id, lock=True)
        if row.status != "ready" or row.control_epoch != epoch or row.control != "resuming":
            return
        if node_epoch not in {epoch - 1, epoch} or node_mode not in {"paused", "agent", "human"}:
            raise HTTPException(409, "云浏览器控制状态无法恢复")
        # A rejected return leaves the worker on the previous paused epoch.
        # An accepted return with a lost acknowledgement requires a new epoch.
        if node_epoch == epoch and node_mode != "paused":
            row.control_epoch += 1
        paused_epoch = row.control_epoch
        await db.commit()
    if node_epoch != paused_epoch or node_mode != "paused":
        await _ack_control(runtime, session_id, paused_epoch, "paused")
    async with user_db(user_id) as db:
        row = await _load(db, session_id, user_id, lock=True)
        await _check_transition(db, row, paused_epoch, "resuming")
        await _set_waiting(db, row)
        await db.commit()


async def _wait_for_return(
    session_id: UUID, user_id: UUID, handoff_id: UUID,
) -> dict:
    stop_waiting = asyncio.get_running_loop().time() + 8
    while True:
        async with user_db(user_id) as db:
            row = await owned_session(db, session_id, user_id)
            handoff = await db.get(CloudBrowserHandoff, handoff_id)
            if handoff and handoff.continuation_run_id:
                return {**await describe(db, row), "continuation_run_id": str(handoff.continuation_run_id)}
            if row.control != "resuming" or row.status != "ready" or asyncio.get_running_loop().time() >= stop_waiting:
                raise await _epoch_conflict(db, row)
        await asyncio.sleep(0.15)


async def return_control(
    request, session_id: UUID, user_id: UUID, handoff_id: UUID, request_id: str, expected_epoch: int,
    *, result_reviewed: bool = False,
) -> dict:
    from agent_platform.cloud_browser import viewer
    from agent_platform.cloud_browser.chat_integration import (
        prepare_continuation,
        start_continuation,
    )
    from agent_platform.core import chat_runs

    fingerprint = digest({"epoch": expected_epoch, "handoff": str(handoff_id), "reviewed": result_reviewed})
    async with user_db(user_id) as db:
        row = await owned_session(db, session_id, user_id, lock=True)
        handoff = await db.get(CloudBrowserHandoff, handoff_id)
        if handoff is None or handoff.session_id != row.id:
            raise missing()
        if row.handoff_id == handoff_id and row.control == "resuming" and row.control_epoch in {
            expected_epoch + 1, expected_epoch + 2,
        }:
            prior = await db.get(CloudBrowserCommand, (row.id, f"control:{request_id}"))
            if prior and (prior.operation != "return" or prior.digest != fingerprint):
                raise HTTPException(409, {"code": "cloud_browser_control_request_conflict"})
            await db.rollback()
            return await _wait_for_return(session_id, user_id, handoff_id)
        receipt, cached = await _control_retry(db, row, request_id, "return", fingerprint)
        if cached is not None:
            return cached
        if handoff.continuation_run_id:
            return {**await describe(db, row), "continuation_run_id": str(handoff.continuation_run_id)}
        if row.handoff_id != handoff_id or row.control_epoch != expected_epoch or row.control not in {
            "human", "waiting_user",
        } or row.status != "ready" or expired(row.expires_at):
            raise await _epoch_conflict(db, row)
        source = await db.get(ChatRun, handoff.source_run_id, populate_existing=True)
        if source:
            await chat_runs.expire_run(db, source)
        if source is None or source.status == "running":
            raise HTTPException(409, {"code": "cloud_browser_source_run_active", "session": await describe(db, row)})
        if handoff.requires_review and not result_reviewed:
            raise HTTPException(409, {"code": "cloud_browser_user_review_required", "session": await describe(db, row)})
        row.control = "resuming"
        row.control_epoch += 1
        row.expires_at = min(row.expires_at.replace(tzinfo=UTC), deadline(row, TRANSITION_TTL))
        epoch = row.control_epoch
        db.add(receipt)
        await db.commit()

    try:
        runtime = get_runtime()
        await viewer.revoke(session_id, expected_epoch)
        await _ack_control(runtime, session_id, epoch, "paused")
        async with user_db(user_id) as db:
            row = await owned_session(db, session_id, user_id, lock=True)
            await _check_transition(db, row, epoch, "resuming")
            row.control_epoch += 1
            epoch = row.control_epoch
            await db.commit()
        await _ack_control(runtime, session_id, epoch, "agent")
        async with user_db(user_id) as db:
            row = await _load(db, session_id, user_id)
            await _locked_chat(db, row.chat_session_id, user_id)
            row = await owned_session(db, session_id, user_id, lock=True)
            await _check_transition(db, row, epoch, "resuming")
            handoff = await db.get(CloudBrowserHandoff, handoff_id, with_for_update=True)
            if handoff is None or handoff.continuation_run_id:
                raise await _epoch_conflict(db, row)
            run = await prepare_continuation(db, request, row, handoff)
            _grant(db, row, run)
            row.control, row.reason = "agent", None
            handoff.continuation_run_id, handoff.start_state = run.id, "pending_start"
            if result_reviewed:
                handoff.reviewed_at = now()
            await db.flush()
            result = await _persist_control_receipt(db, row, request_id)
    except (Exception, asyncio.CancelledError) as error:
        await _fail_command(session_id, user_id, f"control:{request_id}", unknown=False)
        try:
            await _restore_waiting(session_id, user_id, epoch)
        except Exception:
            await stop(session_id, user_id, reason="handoff_failed", check_access=False)
        if isinstance(error, CloudBrowserRuntimeError):
            raise unavailable(error) from error
        raise

    await start_continuation(request, run)
    return result


async def stop(
    session_id: UUID, user_id: UUID, *, reason: str = "user_stopped",
    check_access: bool = True, expected_run: UUID | None = None, expected_epoch: int | None = None,
    only_if_expired: bool = False, expected_status: str | None = None,
) -> dict:
    from agent_platform.cloud_browser import viewer

    async with user_db(user_id) as db:
        row = await _load(db, session_id, user_id, lock=True)
        if check_access:
            await validate_access(db, row)
        if (
            row.status == "closed" or (expected_run is not None and row.run_id != expected_run)
            or (expected_epoch is not None and row.control_epoch != expected_epoch)
            or (expected_status is not None and row.status != expected_status)
            or (only_if_expired and not expired(row.expires_at))
        ):
            return await describe(db, row)
        if expected_run is not None and reason == "run_finished" and row.control in {
            "pausing", "waiting_user", "human", "resuming",
        }:
            return await describe(db, row)
        close_directly = row.status == "reserved"
        if row.status != "closing":
            row.status, row.reason = ("closed" if close_directly else "closing"), reason
            row.control_epoch += 1
            await _unknown_commands(db, row)
            await _revoke_grant(db, row.run_id)
        if row.run_id and reason not in {"run_finished", "tool_closed", "preview_replaced"}:
            await db.execute(update(ChatRun).where(
                ChatRun.id == row.run_id, ChatRun.user_id == user_id, ChatRun.status == "running",
            ).values(stop_requested=True))
        result = await describe(db, row) if close_directly else None
        await db.commit()
        if result is not None:
            return result
    # If either acknowledgement fails, preserve closing for the reaper.
    cleanup = await asyncio.gather(
        viewer.revoke(session_id), get_runtime().stop(str(session_id)), return_exceptions=True,
    )
    async with user_db(user_id) as db:
        row = await _load(db, session_id, user_id, lock=True)
        if row.status == "closing":
            node_result = cleanup[1]
            snapshot = node_result.get("profile_snapshot_status") if isinstance(node_result, dict) else None
            if snapshot in {"saved", "not_saved"} and row.profile_snapshot_status is None:
                row.profile_snapshot_status = snapshot
            if cleanup[0] is None and isinstance(node_result, dict) and node_result.get("status") == "stopped":
                row.status = "closed"
        result = await describe(db, row)
        if row.status == "closed" and row.reason == "chat_deleted":
            await db.delete(row)
        await db.commit()
        return result


async def finish_run(run_id: UUID, user_id: UUID, outcome: str = "interrupted") -> bool:
    from agent_platform.cloud_browser.manual import restore_control
    from agent_platform.core.chat_runs import OWNER

    async with user_db(user_id) as db:
        grant = await db.get(CloudBrowserRunGrant, run_id)
        if grant is None or grant.user_id != user_id:
            return False
        row = await _load(db, grant.session_id, user_id, lock=True)
        if row.run_id == run_id and row.status == "preview":
            return False
        if row.run_id == run_id and row.status == "ready" and row.control == "resuming" and not row.handoff_id:
            await restore_control(db, row)
            return False
        handoff = await db.get(CloudBrowserHandoff, row.handoff_id) if row.handoff_id else None
        if (
            outcome == "completed" and row.run_id == run_id and row.status == "ready"
            and row.control == "agent" and row.bound_at is not None and not expired(row.expires_at)
            and (
                handoff is None
                or (handoff.session_id == row.id and handoff.continuation_run_id == run_id
                    and handoff.start_state == "claimed")
            )
        ):
            run = await db.get(ChatRun, run_id, with_for_update=True, populate_existing=True)
            try:
                await validate_access(db, row)
                access_valid = True
            except HTTPException:
                access_valid = False
            if (
                access_valid and run is not None and run.status == "running" and run.user_id == user_id
                and run.owner == OWNER and not run.stop_requested and run.session_id == row.chat_session_id
                and (
                    run.resumed_from == handoff.source_run_id if handoff else run.request.get("_cloud_browser_from_manual")
                )
                and not grant.revoked_at and not expired(grant.expires_at)
                and not await _unknown_commands(db, row)
            ):
                # Keep the epoch so existing read-only RFB streams keep working.
                # The locked session transition and revoked grant fence agent commands.
                row.status = "preview"
                row.expires_at = deadline(row, IDLE_TTL)
                if handoff:
                    handoff.start_state = "finished"
                await _revoke_grant(db, run_id)
                await db.commit()
                return False
        await db.execute(update(CloudBrowserHandoff).where(
            CloudBrowserHandoff.continuation_run_id == run_id, CloudBrowserHandoff.user_id == user_id,
            CloudBrowserHandoff.start_state == "claimed",
        ).values(start_state="finished"))
        if handoff and handoff.source_run_id == row.run_id == run_id and row.status == "ready":
            if await _unknown_commands(db, row):
                handoff.requires_review = True
            await _revoke_grant(db, run_id)
            await db.commit()
            return True
        sid = row.id
        await db.commit()
    result = await stop(sid, user_id, reason="run_finished", check_access=False, expected_run=run_id)
    if result["status"] != "ready" or not result["handoff_id"]:
        return False
    async with user_db(user_id) as db:
        handoff = await db.get(CloudBrowserHandoff, UUID(result["handoff_id"]))
        return handoff is not None and handoff.source_run_id == run_id


async def extend_origins(session_id: UUID, user_id: UUID, additions: list[str]) -> dict:
    additions = normalize_origins(additions)
    if additions == ["*"]:
        raise HTTPException(422, "请输入要补充授权的指定网站")
    async with user_db(user_id) as db:
        row = await owned_session(db, session_id, user_id, lock=True)
        if row.status not in {"reserved", "ready"} or expired(row.expires_at):
            raise HTTPException(409, "当前无法更新云浏览器访问范围")
        if row.origins == ["*"]:
            return await describe(db, row)
        if row.control in {"pausing", "resuming"}:
            raise HTTPException(409, "当前无法更新云浏览器访问范围")
        row.origins = normalize_origins(sorted({*row.origins, *additions}))
        ready, epoch = row.status == "ready", row.control_epoch
        approved = list(row.origins)
        result = await describe(db, row)
        # Commit ownership-approved policy before applying it in the worker.
        # If delivery fails, the worker retains the stricter previous scope.
        await db.commit()
    if ready:
        try:
            await get_runtime().set_origins(str(session_id), epoch, approved)
        except CloudBrowserRuntimeError as error:
            raise unavailable(error) from error
    return result


async def prepare_chat_removal(
    db: AsyncSession, chat_id: UUID, user_id: UUID, *, delete_session: bool,
) -> None:
    from sqlalchemy import delete

    sessions = (await db.scalars(select(CloudBrowserSession).where(
        CloudBrowserSession.chat_session_id == chat_id, CloudBrowserSession.user_id == user_id,
    ).with_for_update())).all()
    if not delete_session and any(row.status != "closed" for row in sessions):
        raise HTTPException(409, "请先结束云浏览器，再清理聊天")
    ids = [row.id for row in sessions]
    if not ids:
        return
    for model in (CloudBrowserCommand, CloudBrowserRunGrant, CloudBrowserHandoff):
        await db.execute(delete(model).where(model.session_id.in_(ids), model.user_id == user_id))
    for row in sessions:
        row.handoff_id, row.run_id = None, None
        if delete_session:
            if row.status in {"reserved", "closed"}:
                await db.delete(row)
                continue
            # Keep the profile lease until the node confirms it removed the
            # container. The reaper closes and removes this tombstone row.
            row.status, row.reason = "closing", "chat_deleted"
            row.control_epoch += 1
            row.current_origin = None
