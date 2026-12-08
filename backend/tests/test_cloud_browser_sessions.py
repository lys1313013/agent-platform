"""Cloud browser state transitions against the production PostgreSQL migration."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from agent_platform.cloud_browser import lifecycle, profiles, service, viewer
from agent_platform.cloud_browser.models import (
    CloudBrowserCommand,
    CloudBrowserHandoff,
    CloudBrowserRunGrant,
)
from agent_platform.cloud_browser.routes import CreateSession, create_session
from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError
from agent_platform.core import chat_runs
from agent_platform.db.models import (
    Agent,
    CloudBrowserProfile,
    CloudBrowserSession,
    Session,
    Tenant,
    TenantMembership,
    User,
)

pytestmark = pytest.mark.postgres


@pytest.fixture
def browser_node(monkeypatch, engine):
    def control_ack(_id, epoch, mode):
        return {"epoch": epoch, "mode": mode}

    node = SimpleNamespace(
        enabled=True, node_id=AsyncMock(return_value=uuid4()),
        ensure=AsyncMock(return_value={"status": "ready", "epoch": 1}),
        command=AsyncMock(return_value={"status": "ready"}),
        set_control=AsyncMock(side_effect=control_ack), stop=AsyncMock(return_value={"status": "stopped"}),
        health=AsyncMock(), set_origins=AsyncMock(), persistence_available=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(service, "get_runtime", lambda: node)
    monkeypatch.setattr(profiles, "persistence_available", node.persistence_available)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(service, "get_session_factory", lambda: factory)
    monkeypatch.setattr(chat_runs, "get_session_factory", lambda: factory)
    monkeypatch.setattr(viewer, "revoke", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_runs.notifier, "publish", AsyncMock())
    return node


async def _chat(db):
    user_id, tenant_id, other_tenant, agent_id = (uuid4() for _ in range(4))
    chat = Session(id=uuid4(), user_id=user_id, agent_id=agent_id)
    db.add_all([
        User(id=user_id, username="browser", email="browser@example.org", password_hash="unused",
             tenant_id=other_tenant),
        Tenant(id=tenant_id, name="Execution tenant", slug="execution"),
        Tenant(id=other_tenant, name="UI tenant", slug="selection"),
        TenantMembership(user_id=user_id, tenant_id=tenant_id),
        Agent(id=agent_id, name="Browser", tenant_id=tenant_id, created_by=user_id, enabled_tools=[
            "cloud_browser_open", "cloud_browser_navigate", "cloud_browser_request_help", "cloud_browser_observe",
            "cloud_browser_close",
        ]),
        chat,
    ])
    await db.commit()
    return chat, tenant_id


async def _bound_browser(db, chat, tenant_id, origins):
    row = await service.reserve(db, chat.user_id, chat.id, uuid4(), origins, None)
    run = await chat_runs.reserve(db, chat.user_id, chat.id, {
        "cloud_browser_session_id": str(row.id),
        "browser_private": True,
    }, tenant_id=tenant_id)
    await service.bind_run(db, row.id, chat, run)
    await db.commit()
    return row, run


async def test_public_origins_are_explicit_and_stay_explicit_on_wire(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    with pytest.raises(HTTPException) as error:
        await service.reserve(db, chat.user_id, chat.id, uuid4(), [], None)
    assert error.value.status_code == 422

    row, run = await _bound_browser(db, chat, tenant_id, ["*"])
    assert row.tenant_id == tenant_id
    assert row.profile_id is not None
    await service.command(row.id, run.id, chat.user_id, "open", {}, "call-open")
    browser_node.ensure.assert_awaited_once_with(
        str(row.id), 1, ["*"], str(row.profile_id), tenant_id=str(tenant_id), user_id=str(chat.user_id),
    )


async def test_reservation_defaults_to_public_origin_and_preserves_explicit_requests(db_session, browser_node):
    db = db_session
    chat, _ = await _chat(db)
    user = await db.get(User, chat.user_id)
    create = {"chat_session_id": chat.id, "request_id": uuid4()}
    public = await create_session(CreateSession(**create), user, db)
    assert public["origins"] == ["*"] and "origins" not in public["allowed_actions"]
    assert await create_session(CreateSession(**create, origins=["*"]), user, db) == public
    with pytest.raises(HTTPException) as conflict:
        await create_session(CreateSession(**create, origins=["https://example.org"]), user, db)
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as invalid:
        await create_session(CreateSession(**create, origins=[]), user, db)
    assert invalid.value.status_code == 422

    row = await service.owned_session(db, UUID(public["session_id"]), user.id)
    row.status, row.control = "ready", "pausing"
    await db.commit()
    before = await service.current(db, chat.id, user.id)
    assert await service.extend_origins(row.id, user.id, ["https://second.example"]) == before
    browser_node.set_origins.assert_not_awaited()


async def test_unavailable_storage_creates_no_reservation_and_retry_replays_existing(db_session, browser_node):
    db = db_session
    chat, _ = await _chat(db)
    user = await db.get(User, chat.user_id)
    request = CreateSession(chat_session_id=chat.id, request_id=uuid4())
    browser_node.persistence_available.return_value = False
    with pytest.raises(HTTPException) as error:
        await create_session(request, user, db)
    assert error.value.status_code == 503
    assert error.value.detail == {"code": "cloud_browser_profile_storage_unavailable"}
    assert await db.scalar(select(CloudBrowserProfile.id)) is None
    assert await db.scalar(select(CloudBrowserSession.id)) is None

    browser_node.persistence_available.return_value = True
    reserved = await create_session(request, user, db)
    await db.commit()
    browser_node.persistence_available.return_value = False
    assert await create_session(request, user, db) == reserved


async def test_parallel_chats_use_one_default_and_tenants_keep_separate_profiles(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    second_chat = Session(user_id=chat.user_id, agent_id=chat.agent_id)
    user = await db.get(User, chat.user_id)
    other_agent = Agent(
        tenant_id=user.tenant_id, created_by=user.id, name="Other tenant browser", enabled_tools=["cloud_browser_open"],
    )
    db.add_all([second_chat, other_agent, TenantMembership(user_id=user.id, tenant_id=user.tenant_id)])
    await db.flush()
    other_chat = Session(user_id=user.id, agent_id=other_agent.id)
    db.add(other_chat)
    await db.commit()

    async def reserve(chat_id):
        async with service.user_db(user.id) as fresh:
            reserved = await service.reserve(fresh, user.id, chat_id, uuid4(), ["*"], None)
            await fresh.commit()
            return reserved

    concurrent = await asyncio.wait_for(asyncio.gather(
        reserve(chat.id), reserve(second_chat.id), return_exceptions=True,
    ), timeout=5)
    first, conflict = sorted(concurrent, key=lambda result: isinstance(result, HTTPException))
    assert isinstance(first, CloudBrowserSession)
    assert isinstance(conflict, HTTPException)
    assert conflict.status_code == 409
    assert conflict.detail == {"code": "cloud_browser_profile_in_use"}

    other = await reserve(other_chat.id)
    assert other.tenant_id == user.tenant_id and other.profile_id != first.profile_id
    await service.stop(first.id, user.id)
    reopened = await reserve(second_chat.id if first.chat_session_id == chat.id else chat.id)
    assert reopened.id != first.id
    assert reopened.profile_id == first.profile_id
    saved = (await db.scalars(select(CloudBrowserProfile).where(CloudBrowserProfile.is_default))).all()
    assert {(row.tenant_id, row.user_id, row.id) for row in saved} == {
        (tenant_id, user.id, first.profile_id), (user.tenant_id, user.id, other.profile_id),
    }


async def test_legacy_named_profile_and_reservation_are_preserved(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    legacy = CloudBrowserSession(
        user_id=chat.user_id, tenant_id=tenant_id, agent_id=chat.agent_id, chat_session_id=chat.id,
        request_id=uuid4(), request_digest=service.digest({"origins": ["*"], "profile_id": None}),
        origins=["*"], status="closed", control="agent", control_epoch=1, expires_at=service.now(),
    )
    named = CloudBrowserProfile(tenant_id=tenant_id, user_id=chat.user_id, name="Existing login")
    db.add_all([legacy, named])
    await db.commit()

    replay = await service.reserve(db, chat.user_id, chat.id, legacy.request_id, ["*"], None)
    assert replay.id == legacy.id and replay.profile_id is None
    browser_node.persistence_available.assert_not_awaited()
    explicit = await service.reserve(db, chat.user_id, chat.id, uuid4(), ["*"], named.id)
    assert explicit.profile_id == named.id
    await db.commit()
    await service.stop(explicit.id, chat.user_id)

    automatic = await service.reserve(db, chat.user_id, chat.id, uuid4(), ["*"], None)
    assert automatic.profile_id != named.id
    assert (await db.get(CloudBrowserProfile, automatic.profile_id)).is_default
    assert named.name == "Existing login" and not named.is_default


async def test_unknown_write_keeps_receipt_and_requires_human_review(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    row, run = await _bound_browser(db, chat, tenant_id, ["https://example.org"])
    await service.command(row.id, run.id, chat.user_id, "open", {}, "call-open")
    browser_node.command.side_effect = CloudBrowserRuntimeError("cloud_browser_node_unavailable")
    payload = {"url": "https://example.org/path"}
    with pytest.raises(HTTPException) as error:
        await service.command(row.id, run.id, chat.user_id, "navigate", payload, "write")
    assert error.value.detail == {"code": "outcome_unknown"}
    with pytest.raises(HTTPException) as retry:
        await service.command(row.id, run.id, chat.user_id, "navigate", payload, "write")
    assert retry.value.detail == {"code": "cloud_browser_command_unknown"}
    assert browser_node.command.await_count == 2
    receipt = await db.get(CloudBrowserCommand, (row.id, "write"))
    assert receipt.state == "unknown" and receipt.result is None

    state = await service.command(
        row.id, run.id, chat.user_id, "request_help", {"reason": "other"}, "help",
    )
    assert state["control"] == "waiting_user"
    assert state["requires_review"]
    await db.refresh(run)
    assert not run.stop_requested
    assert await service.finish_run(run.id, chat.user_id)
    await chat_runs.finish(run.id, chat.user_id, "browser_handoff")
    with pytest.raises(HTTPException) as review:
        await service.return_control(
            None, row.id, chat.user_id, UUID(state["handoff_id"]), str(uuid4()), state["control_epoch"],
        )
    assert review.value.detail["code"] == "cloud_browser_user_review_required"



async def test_sensitive_return_leaves_browser_waiting_in_new_epoch(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    row, run = await _bound_browser(db, chat, tenant_id, ["https://example.org"])
    await service.command(row.id, run.id, chat.user_id, "open", {}, "open")
    held = await service.command(row.id, run.id, chat.user_id, "request_help", {"reason": "login"}, "help")
    assert held["control_epoch"] == 2
    await chat_runs.finish(run.id, chat.user_id, "browser_handoff")

    async def set_control(_id, epoch, mode):
        if mode == "agent":
            raise CloudBrowserRuntimeError("human_required", 403)
        return {"epoch": epoch, "mode": mode}

    browser_node.set_control.side_effect = set_control
    browser_node.health.return_value = {"epoch": 3, "mode": "paused", "status": "ready"}
    with pytest.raises(HTTPException) as error:
        await service.return_control(None, row.id, chat.user_id, UUID(held["handoff_id"]), str(uuid4()), 2)
    assert error.value.detail == {"code": "human_required"}
    state = await service.current(db, chat.id, chat.user_id)
    assert state["control"] == "waiting_user"
    assert state["control_epoch"] == 4
    browser_node.set_control.assert_awaited_with(str(row.id), 4, "paused")



async def test_simultaneous_returns_create_one_continuation(db_session, browser_node, monkeypatch):
    from agent_platform.cloud_browser import chat_integration

    db = db_session
    chat, tenant_id = await _chat(db)
    row, run = await _bound_browser(db, chat, tenant_id, ["https://example.org"])
    await service.command(row.id, run.id, chat.user_id, "open", {}, "open")
    held = await service.command(row.id, run.id, chat.user_id, "request_help", {"reason": "login"}, "help")
    await chat_runs.finish(run.id, chat.user_id, "browser_handoff")
    requested, allow_return, second_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    wait_for_return = service._wait_for_return
    start = AsyncMock()
    monkeypatch.setattr(chat_integration, "start_continuation", start)

    async def set_control(_id, epoch, mode):
        if mode == "agent":
            requested.set()
            await allow_return.wait()
        return {"epoch": epoch, "mode": mode}

    async def wait_for_first(*args):
        second_waiting.set()
        return await wait_for_return(*args)

    browser_node.set_control.side_effect = set_control
    monkeypatch.setattr(service, "_wait_for_return", wait_for_first)

    def invoke():
        return service.return_control(None, row.id, chat.user_id, UUID(held["handoff_id"]), str(uuid4()), 2)

    first = asyncio.create_task(invoke())
    await asyncio.wait_for(requested.wait(), 2)
    second = asyncio.create_task(invoke())
    await asyncio.wait_for(second_waiting.wait(), 2)
    allow_return.set()
    one, two = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert one["continuation_run_id"] is not None
    assert one["continuation_run_id"] == two["continuation_run_id"]
    start.assert_awaited_once()



async def test_reaper_preserves_browser_after_dispatched_write_and_chat_process_loss(db_session, browser_node):
    db = db_session
    chat, tenant_id = await _chat(db)
    row, run = await _bound_browser(db, chat, tenant_id, ["https://example.org"])
    await service.command(row.id, run.id, chat.user_id, "open", {}, "open")
    db.add(CloudBrowserCommand(
        session_id=row.id, request_id="lost-write", user_id=chat.user_id, run_id=run.id,
        epoch=1, operation="interact", digest="x", state="dispatched",
    ))
    run.heartbeat_at = chat_runs.now() - timedelta(seconds=chat_runs.LEASE_SECONDS + 1)
    run.status = "interrupted"
    await db.commit()

    await lifecycle._maintain_user(None, chat.user_id, {})
    state = await service.current(db, chat.id, chat.user_id)
    await db.refresh(run)
    assert run.status == "browser_handoff"
    assert state["status"] == "ready"
    assert state["control"] == "waiting_user"
    assert state["requires_review"]
    browser_node.stop.assert_not_awaited()


async def _returned_browser(db, monkeypatch):
    from agent_platform.cloud_browser import chat_integration

    chat, tenant_id = await _chat(db)
    row, run = await _bound_browser(db, chat, tenant_id, ["https://example.org"])
    await service.command(row.id, run.id, chat.user_id, "open", {}, "open")
    held = await service.command(row.id, run.id, chat.user_id, "request_help", {"reason": "login"}, "help")
    await chat_runs.finish(run.id, chat.user_id, "browser_handoff")
    started = AsyncMock()
    monkeypatch.setattr(chat_integration, "start_continuation", started)
    return_request = str(uuid4())
    handoff_id = UUID(held["handoff_id"])
    returned = await service.return_control(
        None, row.id, chat.user_id, handoff_id, return_request, held["control_epoch"],
    )
    continuation = started.await_args.args[1]
    async with service.user_db(chat.user_id) as fresh:
        handoff = await fresh.get(CloudBrowserHandoff, handoff_id)
        handoff.start_state = "claimed"
        await fresh.commit()
    return chat, row, continuation, returned, return_request


async def test_successful_continuation_keeps_bounded_read_only_preview(
    db_session, browser_node, monkeypatch,
):
    db = db_session
    chat, row, run, returned, return_request = await _returned_browser(db, monkeypatch)
    clock = service.now()
    monkeypatch.setattr(service, "now", lambda: clock)

    async def completed():
        yield chat_runs.sse({"type": "done"})

    await chat_runs.produce(run, completed())
    async with service.user_db(chat.user_id) as fresh:
        assert (await fresh.get(CloudBrowserRunGrant, run.id)).revoked_at == clock
        assert (await chat_runs.owned(fresh, chat.user_id, run.id)).status == "completed"

    state = await service.current(db, chat.id, chat.user_id)
    assert state["status"] == "preview"
    assert state["control"] == "agent" and state["control_epoch"] == returned["control_epoch"]
    assert set(state["allowed_actions"]) == {"view", "stop"}
    assert state["expires_at"] == (clock + service.IDLE_TTL).isoformat()
    with pytest.raises(HTTPException):
        await service.command(row.id, run.id, chat.user_id, "navigate", {"url": "https://example.org"}, "late")
    with pytest.raises(HTTPException):
        await service.takeover(row.id, chat.user_id, str(uuid4()), state["control_epoch"])
    with pytest.raises(HTTPException):
        await service.extend_origins(row.id, chat.user_id, ["https://other.example"])
    # A regular next turn can proceed while the completed browser remains visible.
    await chat_runs.reserve(db, chat.user_id, chat.id, {}, tenant_id=row.tenant_id)
    await db.commit()

    browser_node.health.return_value = {"status": "ready", "mode": "agent", "epoch": state["control_epoch"]}
    monkeypatch.setattr(lifecycle, "get_runtime", lambda: browser_node)
    clock += timedelta(minutes=1)
    replay = await service.return_control(
        None, row.id, chat.user_id, UUID(state["handoff_id"]), return_request, 2,
    )
    assert replay == state
    await service.finish_run(run.id, chat.user_id, "completed")
    await lifecycle._maintain_user(None, chat.user_id, {})
    assert await service.current(db, chat.id, chat.user_id) == state
    browser_node.stop.assert_not_awaited()

    clock += service.IDLE_TTL
    await lifecycle._maintain_user(None, chat.user_id, {})
    assert (await service.current(db, chat.id, chat.user_id))["status"] == "closed"
    browser_node.stop.assert_awaited_once_with(str(row.id))


@pytest.mark.parametrize("failure", ["failed", "stopped", "unknown_write", "access_revoked", "tool_closed"])
async def test_continuation_does_not_keep_preview_on_failure(
    db_session, browser_node, monkeypatch, failure,
):
    db = db_session
    chat, row, run, returned, _ = await _returned_browser(db, monkeypatch)
    if failure == "unknown_write":
        db.add(CloudBrowserCommand(
            session_id=row.id, request_id="lost", user_id=chat.user_id, run_id=run.id,
            epoch=returned["control_epoch"], operation="interact", digest="x", state="dispatched",
        ))
    elif failure == "stopped":
        (await chat_runs.owned(db, chat.user_id, run.id)).stop_requested = True
    elif failure == "access_revoked":
        agent = await db.get(Agent, row.agent_id)
        agent.enabled_tools = []
    await db.commit()
    if failure == "tool_closed":
        await service.command(row.id, run.id, chat.user_id, "close", {}, "close")

    await service.finish_run(run.id, chat.user_id, "failed" if failure == "failed" else "completed")
    if failure != "access_revoked":
        assert (await service.current(db, chat.id, chat.user_id))["status"] == "closed"
    browser_node.stop.assert_awaited_once_with(str(row.id))


async def test_reservation_replaces_same_tenant_preview_and_replays_request(
    db_session, browser_node, monkeypatch,
):
    db = db_session
    chat, row, run, _, _ = await _returned_browser(db, monkeypatch)
    await service.finish_run(run.id, chat.user_id, "completed")
    await chat_runs.finish(run.id, chat.user_id, "completed")
    original = await service.reserve(db, chat.user_id, chat.id, row.request_id, row.origins, None)
    assert original.id == row.id and original.status == "preview"
    browser_node.stop.assert_not_awaited()
    await db.commit()

    other_chat = Session(user_id=chat.user_id, agent_id=chat.agent_id)
    db.add(other_chat)
    await db.commit()
    request_id = uuid4()
    replacement = await asyncio.wait_for(
        service.reserve(db, chat.user_id, other_chat.id, request_id, row.origins, None),
        timeout=3,
    )
    await db.commit()
    assert replacement.status == "reserved" and replacement.id != row.id
    assert replacement.profile_id == row.profile_id
    replay = await service.reserve(db, chat.user_id, other_chat.id, request_id, row.origins, None)
    assert replay.id == replacement.id
    assert (await service.current(db, chat.id, chat.user_id))["status"] == "closed"
    with pytest.raises(HTTPException) as blocked:
        await service.reserve(db, chat.user_id, chat.id, uuid4(), row.origins, None)
    assert blocked.value.detail["code"] == "cloud_browser_profile_in_use"
    browser_node.stop.assert_awaited_once_with(str(row.id))


async def test_late_chat_stop_closes_preview_capped_by_absolute_lifetime(
    db_session, browser_node, monkeypatch,
):
    db = db_session
    chat, row, run, _, _ = await _returned_browser(db, monkeypatch)
    await db.refresh(row)
    clock = row.expires_at - timedelta(seconds=1)
    # Make the absolute deadline fall before a fresh idle window.
    row.bound_at = clock - service.ABSOLUTE_TTL + timedelta(minutes=1)
    await db.commit()
    monkeypatch.setattr(service, "now", lambda: clock)
    await service.finish_run(run.id, chat.user_id, "completed")
    state = await service.current(db, chat.id, chat.user_id)
    assert state["status"] == "preview"
    assert state["expires_at"] == (clock + timedelta(minutes=1)).isoformat()
    await chat_runs.finish(run.id, chat.user_id, "completed")
    await chat_runs.stop(db, chat.user_id, run.id)
    await service.finish_run(run.id, chat.user_id, "completed")
    assert (await service.current(db, chat.id, chat.user_id))["status"] == "closed"
    browser_node.stop.assert_awaited_once_with(str(row.id))
