"""Standalone Chromium lifecycle against the production PostgreSQL migration."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from agent_platform.cloud_browser import lifecycle, manual, service, viewer
from agent_platform.cloud_browser.models import CloudBrowserRunGrant
from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError
from agent_platform.core import chat_runs
from agent_platform.db.models import (
    ChatRun,
    CloudBrowserSession,
    Message,
    Session,
    TenantMembership,
)
from tests.test_cloud_browser_sessions import _chat
from tests.test_cloud_browser_sessions import browser_node as _browser_node

browser_node = _browser_node

pytestmark = pytest.mark.postgres


async def _open(db, chat, request_id=None):
    state = await manual.open_browser(db, chat.id, chat.user_id, request_id or uuid4())
    await db.commit()
    return state


async def _send(db, chat, tenant_id, session_id):
    run = await chat_runs.reserve(db, chat.user_id, chat.id, {
        "cloud_browser_session_id": str(session_id),
        "browser_private": True,
    }, tenant_id=tenant_id)
    row = await service.bind_run(db, session_id, chat, run)
    await db.commit()
    return row, run


async def test_open_is_a_real_unbound_browser_and_idempotent(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    request_id = uuid4()
    state = await _open(db, chat, request_id)
    session_id = UUID(state["session_id"])
    row = await db.get(CloudBrowserSession, session_id)
    assert (state["status"], state["control"], state["standalone"]) == ("ready", "human", True)
    assert set(state["allowed_actions"]) == {"control", "stop"}
    assert row.run_id is None and row.handoff_id is None and row.tenant_id == tenant_id
    assert await db.scalar(select(func.count()).select_from(ChatRun)) == 0
    assert await db.scalar(select(func.count()).select_from(Message)) == 0
    assert await _open(db, chat, request_id) == state
    assert await _open(db, chat) == state
    assert await service.current(db, chat.id, chat.user_id) == state
    browser_node.ensure.assert_awaited_once_with(
        str(session_id), 1, ["*"], str(row.profile_id), tenant_id=str(tenant_id), user_id=str(chat.user_id),
    )
    browser_node.set_control.assert_awaited_once_with(str(session_id), 2, "human")


async def test_only_the_session_node_can_reap_a_browser(db_session, browser_node, monkeypatch):
    db = db_session
    node_id = await browser_node.node_id()
    monkeypatch.setattr(lifecycle, "get_runtime", lambda: browser_node)
    chat, _ = await _chat(db)
    chat_id, user_id = chat.id, chat.user_id
    state = await _open(db, chat)
    session_id = UUID(state["session_id"])
    row = await db.get(CloudBrowserSession, session_id)
    assert row.node_id == node_id

    # A different node has no worker for this session, even though the owner is healthy.
    browser_node.node_id.return_value = uuid4()
    browser_node.health.side_effect = CloudBrowserRuntimeError("cloud_browser_worker_lost", 409)
    failures = {}
    for _ in range(3):
        await lifecycle._maintain_user(None, user_id, failures)
    browser_node.health.assert_not_awaited()
    browser_node.stop.assert_not_awaited()
    assert await service.current(db, chat_id, user_id) is None

    with pytest.raises(HTTPException) as error:
        await manual.open_browser(db, chat_id, user_id, uuid4())
    assert error.value.detail == {"code": "cloud_browser_other_node"}
    await db.rollback()
    with pytest.raises(HTTPException) as error:
        await service.stop(session_id, user_id)
    assert error.value.status_code == 404

    browser_node.node_id.return_value = node_id
    assert await service.current(db, chat_id, user_id) == state
    row = await db.get(CloudBrowserSession, session_id)
    row.expires_at = service.now() - timedelta(seconds=1)
    await db.commit()
    browser_node.stop.return_value = {"status": "stopped", "profile_snapshot_status": "saved"}
    await lifecycle._maintain_user(None, user_id, failures)
    browser_node.stop.assert_awaited_once_with(str(session_id))
    closed = await service.current(db, chat_id, user_id)
    assert (closed["status"], closed["profile_snapshot_status"]) == ("closed", "saved")


async def test_parallel_open_only_starts_one_worker(db_session, browser_node):
    chat, _ = await _chat(db_session)
    provisioning, finish = asyncio.Event(), asyncio.Event()

    async def provision(*args, **kwargs):
        provisioning.set()
        await finish.wait()
        return {"status": "ready", "epoch": 1}

    browser_node.ensure.side_effect = provision

    async def open_independently():
        async with service.user_db(chat.user_id) as db:
            return await _open(db, chat)

    task = asyncio.create_task(open_independently())
    try:
        await asyncio.wait_for(provisioning.wait(), 5)
        concurrent = await asyncio.wait_for(open_independently(), 5)
        assert concurrent["status"] == "starting" and concurrent["standalone"]
    finally:
        finish.set()
        ready = await task
    assert ready["status"] == "ready" and ready["session_id"] == concurrent["session_id"]
    browser_node.ensure.assert_awaited_once()


async def test_refresh_rotates_writer_and_send_binds_existing_browser(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    state = await _open(db, chat)
    session_id, epoch = UUID(state["session_id"]), state["control_epoch"]
    await service.viewer_disconnected(session_id, chat.user_id, epoch)
    state = await service.current(db, chat.id, chat.user_id)
    assert state["control_epoch"] == epoch + 1 and state["control"] == "human"

    row, run = await _send(db, chat, tenant_id, session_id)
    assert row.control == "resuming" and row.run_id == run.id
    grant = await db.get(CloudBrowserRunGrant, run.id)
    assert grant.session_id == session_id
    await service.viewer_disconnected(session_id, chat.user_id, epoch + 1)
    await manual.activate_run(run)
    state = await service.current(db, chat.id, chat.user_id)
    assert (state["control_epoch"], state["control"], state["standalone"]) == (epoch + 2, "agent", False)
    assert await _open(db, chat) == state
    viewer.revoke.assert_awaited_with(session_id, epoch + 1)
    await service.command(session_id, run.id, chat.user_id, "open", {}, "agent-open")
    browser_node.ensure.assert_awaited_once()
    assert browser_node.command.await_args.args[:3] == (str(session_id), epoch + 2, "open")

    assert not await service.finish_run(run.id, chat.user_id, "completed")
    run.status = "completed"
    await db.commit()
    state = await _open(db, chat)
    assert state["session_id"] == str(session_id) and state["standalone"]
    assert (state["status"], state["control"]) == ("ready", "human")


async def test_failed_sensitive_transfer_restores_manual_input(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    state = await _open(db, chat)
    session_id, epoch = UUID(state["session_id"]), state["control_epoch"]
    _, run = await _send(db, chat, tenant_id, session_id)

    async def control_ack(_session_id, new_epoch, mode):
        if mode == "agent":
            raise CloudBrowserRuntimeError("human_required", 403)
        return {"epoch": new_epoch, "mode": mode}

    browser_node.set_control.side_effect = control_ack
    browser_node.health.return_value = {"status": "ready", "epoch": epoch, "mode": "human"}
    with pytest.raises(HTTPException) as denied:
        await manual.activate_run(run)
    assert denied.value.detail["code"] == "human_required"
    assert not await service.finish_run(run.id, chat.user_id, "failed")
    state = await service.current(db, chat.id, chat.user_id)
    assert (state["control_epoch"], state["control"], state["standalone"]) == (epoch + 1, "human", True)
    assert (await db.get(CloudBrowserRunGrant, run.id, populate_existing=True)).revoked_at is not None
    browser_node.command.assert_not_awaited()
    browser_node.stop.assert_not_awaited()


async def test_manual_access_and_cross_chat_profile_snapshot(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    state = await _open(db, chat)
    session_id = UUID(state["session_id"])
    row = await db.get(CloudBrowserSession, session_id)
    user_id, profile_id = chat.user_id, row.profile_id
    second = Session(id=uuid4(), user_id=user_id, agent_id=chat.agent_id)
    db.add(second)
    await db.commit()

    with pytest.raises(HTTPException) as conflict:
        await _open(db, second)
    assert conflict.value.detail["code"] == "cloud_browser_profile_in_use"
    await db.rollback()
    await db.refresh(second)
    browser_node.stop.return_value = {"status": "stopped", "profile_snapshot_status": "saved"}
    stopped = await service.stop(session_id, user_id)
    assert stopped["profile_snapshot_status"] == "saved"
    reopened = await _open(db, second)
    assert reopened["session_id"] != str(session_id)
    assert browser_node.ensure.await_args.args[3] == str(profile_id)

    membership = await db.scalar(select(TenantMembership).where(
        TenantMembership.tenant_id == tenant_id, TenantMembership.user_id == user_id,
    ))
    await db.delete(membership)
    await db.commit()
    with pytest.raises(HTTPException) as denied:
        await _open(db, second)
    assert denied.value.status_code == 403


async def test_open_replaces_legacy_unbound_reservation_with_a_persistent_browser(db_session, browser_node):
    db = db_session
    chat, _ = await _chat(db)
    legacy = await service.reserve(db, chat.user_id, chat.id, uuid4(), ["*"], None)
    legacy.profile_id = None
    await db.commit()

    state = await _open(db, chat)
    assert state["session_id"] != str(legacy.id) and state["standalone"]
    assert browser_node.ensure.await_args.args[3] is not None
    assert (legacy.status, legacy.reason) == ("closed", "legacy_reservation_replaced")


async def test_open_other_chat_saves_completed_preview_before_reusing_profile(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    state = await _open(db, chat)
    previous_id = UUID(state["session_id"])
    row, run = await _send(db, chat, tenant_id, previous_id)
    await manual.activate_run(run)
    assert not await service.finish_run(run.id, chat.user_id, "completed")
    run.status = "completed"
    second = Session(id=uuid4(), user_id=chat.user_id, agent_id=chat.agent_id)
    db.add(second)
    await db.commit()

    browser_node.stop.return_value = {"status": "stopped", "profile_snapshot_status": "saved"}
    state = await _open(db, second)
    assert state["session_id"] != str(previous_id)
    assert browser_node.ensure.await_args.args[3] == str(row.profile_id)
    await db.refresh(row)
    assert (row.status, row.profile_snapshot_status) == ("closed", "saved")


async def test_preparation_failure_restores_control_before_agent_starts(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    state = await _open(db, chat)
    session_id, epoch = UUID(state["session_id"]), state["control_epoch"]
    _, run = await _send(db, chat, tenant_id, session_id)

    browser_node.health.return_value = {"status": "ready", "epoch": epoch, "mode": "human"}
    assert not await service.finish_run(run.id, chat.user_id, "failed")
    current = await service.current(db, chat.id, chat.user_id)
    assert (current["control_epoch"], current["control"], current["standalone"]) == (epoch + 1, "human", True)
    assert (await db.get(CloudBrowserRunGrant, run.id)).revoked_at is not None
    browser_node.command.assert_not_awaited()
    browser_node.stop.assert_not_awaited()


async def test_spent_standalone_writer_rotates_after_gateway_reconnect(monkeypatch):
    ticket = viewer._Ticket(
        user_id=uuid4(), tenant_id=uuid4(), session_id=uuid4(), credential_version=1,
        origin="https://example.org", role="control", epoch=12, standalone=True,
    )
    redis = SimpleNamespace(eval=AsyncMock(side_effect=[ticket.model_dump_json(), True, True]))
    socket = SimpleNamespace(
        cookies={viewer._COOKIE: "ticket"}, url=SimpleNamespace(query=""),
        scope={"subprotocols": ["binary"]}, close=AsyncMock(),
    )

    @asynccontextmanager
    async def spent_stream(*args):
        raise CloudBrowserRuntimeError("cloud_browser_stream_rejected", 403)
        yield

    disconnected = AsyncMock()
    monkeypatch.setattr(viewer, "_redis", lambda: redis)
    monkeypatch.setattr(viewer, "_origin", lambda _: ticket.origin)
    monkeypatch.setattr(viewer, "_authorize", AsyncMock())
    monkeypatch.setattr(viewer, "get_runtime", lambda: SimpleNamespace(open_stream=spent_stream))
    monkeypatch.setattr(service, "viewer_disconnected", disconnected)
    await viewer.stream(socket, uuid4())

    disconnected.assert_awaited_once_with(ticket.session_id, ticket.user_id, ticket.epoch)
    assert redis.eval.await_args.args[-2] == "1"
