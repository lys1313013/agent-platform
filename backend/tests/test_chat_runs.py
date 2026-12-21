"""Durable runtime tests use an isolated SQLite DB, never application data."""
import asyncio
import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from agent_platform.core import chat_runs as runtime
from agent_platform.core.task_scope import call_key, track_task
from agent_platform.db.models import ChatRun, ChatRunEvent, CloudBrowserSession, Message, Session


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kwargs):
    return "JSON"


@pytest_asyncio.fixture
async def factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    async with engine.begin() as conn:
        for model in (Session, Message, ChatRun, ChatRunEvent, CloudBrowserSession):
            await conn.run_sync(model.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(runtime, "get_session_factory", lambda: factory)
    # Lifecycle tests isolate authorization; test_execution_security covers real membership.
    from unittest.mock import AsyncMock
    monkeypatch.setattr(runtime, "authorize_session", AsyncMock(return_value=uuid4()))
    yield factory
    await runtime.shutdown()
    await engine.dispose()


async def reserve(factory, *, session=None, user=None, resumed_from=None):
    user = user or uuid4()
    async with factory() as db:
        if session is None:
            session = uuid4()
            db.add(Session(id=session, user_id=user, title="test"))
            await db.commit()
        run = await runtime.reserve(db, user, session, {"message": "test"}, resumed_from)
        db.add(Message(id=run.assistant_message_id, session_id=session, user_id=user, role="assistant", content=""))
        await db.commit()
    return run


async def test_latest_only_locks_when_it_must_expire_a_stale_running_job(factory):
    from sqlalchemy import event

    run = await reserve(factory)
    async with factory() as db:
        engine = db.bind.sync_engine
        locked_reads = []

        def capture(_connection, statement, *_args):
            if getattr(statement, "_for_update_arg", None) is not None:
                locked_reads.append(statement)

        event.listen(engine, "before_execute", capture)
        try:
            active = await runtime.latest(db, run.user_id, run.session_id)
            assert active.status == "running"
            assert not locked_reads
            active.heartbeat_at = runtime.now() - timedelta(seconds=runtime.LEASE_SECONDS + 1)
            await db.commit()
            finished = await runtime.latest(db, run.user_id, run.session_id)
            assert finished.status == "interrupted"
            assert len(locked_reads) == 1
            assert locked_reads[0]._for_update_arg.skip_locked
            await runtime.latest(db, run.user_id, run.session_id)
            assert len(locked_reads) == 1
        finally:
            event.remove(engine, "before_execute", capture)


@pytest.mark.postgres
async def test_latest_does_not_wait_for_a_locked_stale_run(engine, db_session, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(runtime, "authorize_session", AsyncMock(return_value=uuid4()))
    pg_factory = async_sessionmaker(engine, expire_on_commit=False)
    run = await reserve(pg_factory)
    async with pg_factory() as db:
        row = await runtime.owned(db, run.user_id, run.id)
        row.heartbeat_at = runtime.now() - timedelta(seconds=runtime.LEASE_SECONDS + 1)
        await db.commit()

    async with pg_factory() as writer:
        await runtime.owned(writer, run.user_id, run.id, lock=True)
        visible = await asyncio.wait_for(runtime.latest(db_session, run.user_id, run.session_id), 2)
        assert visible.status == "running"

    expired = await runtime.latest(db_session, run.user_id, run.session_id)
    assert expired.status == "interrupted"


async def current(factory, run):
    async with factory() as db:
        return await runtime.owned(db, run.user_id, run.id)


async def test_idle_subscriber_skips_event_query_and_releases_connection(factory):
    from sqlalchemy import event

    run = await reserve(factory)
    engine = factory.kw["bind"]
    statements = []

    def capture(_connection, statement, *_args):
        statements.append(str(statement))

    event.listen(engine.sync_engine, "before_execute", capture)
    stream = runtime.subscribe(run.id, run.user_id)
    try:
        assert events([await anext(stream)])[0]["type"] == "run"
        assert await anext(stream) == ": ping\n\n"
        assert not any("chat_run_events" in statement for statement in statements)
        assert engine.sync_engine.pool.checkedout() == 0
    finally:
        await stream.aclose()
        event.remove(engine.sync_engine, "before_execute", capture)


async def test_revocation_after_subscribe_header_prevents_replay(factory, monkeypatch):
    from unittest.mock import AsyncMock

    run = await reserve(factory)
    await runtime.append(run.id, run.user_id, [{"type": "text", "content": "private"}])
    stream = runtime.subscribe(run.id, run.user_id)
    try:
        assert events([await anext(stream)])[0]["type"] == "run"
        monkeypatch.setattr(runtime, "authorize_session", AsyncMock(side_effect=HTTPException(403)))
        assert events([await anext(stream)])[0]["type"] == "access_revoked"
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await stream.aclose()


@pytest.mark.parametrize("error_type", [SQLAlchemyTimeoutError, ConnectionRefusedError])
async def test_finalize_still_persists_terminal_status_after_event_storage_failure(
    factory, monkeypatch, error_type,
):
    from unittest.mock import AsyncMock

    run = await reserve(factory)
    append = AsyncMock(side_effect=error_type("event storage unavailable"))
    monkeypatch.setattr(runtime, "append", append)

    async def source():
        yield runtime.sse({"type": "text_delta", "content": "pending"})

    await runtime.produce(run, source())

    assert append.await_count == 2
    assert (await current(factory, run)).status == "failed"


def events(chunks):
    return [json.loads(chunk[6:]) for chunk in chunks if chunk.startswith("data: ")]


async def test_disconnect_and_two_subscribers_do_not_restart_worker(factory):
    run = await reserve(factory)
    release = asyncio.Event()
    started = asyncio.Event()
    executions = 0

    async def source():
        nonlocal executions
        executions += 1
        yield runtime.sse({"type": "tool_call", "id": "t", "name": "write", "arguments": {}})
        yield runtime.sse({"type": "tool_result", "tool_call_id": "t", "status": "ok", "preview": "saved"})
        started.set()
        await release.wait()
        yield runtime.sse({"type": "done", "message_id": str(run.assistant_message_id), "content": "finished"})

    runtime.start(run, source())
    await asyncio.wait_for(started.wait(), 2)
    stream = runtime.subscribe(run.id, run.user_id)
    assert (await anext(stream)).startswith("data: ")
    await stream.aclose()
    assert not runtime._workers[run.id].done()
    release.set()
    one, two = await asyncio.gather(
        collect(runtime.subscribe(run.id, run.user_id)),
        collect(runtime.subscribe(run.id, run.user_id)),
    )
    assert executions == 1
    assert [e["type"] for e in events(one)] == [e["type"] for e in events(two)]
    assert events(one)[-1]["status"] == "completed"
    async with factory() as db:
        message = await db.get(Message, run.assistant_message_id)
        assert message.content == "finished"


async def collect(source):
    return [chunk async for chunk in source]


async def test_stop_cancels_children_and_preserves_unknown_tool(factory):
    run = await reserve(factory)
    ready = asyncio.Event()
    child_stopped = asyncio.Event()

    async def child():
        try:
            await asyncio.Event().wait()
        finally:
            child_stopped.set()

    async def source():
        yield runtime.sse({"type": "tool_call", "id": "x", "name": "submit_order", "arguments": {}})
        track_task(child())
        await asyncio.sleep(0)
        ready.set()
        await asyncio.Event().wait()
        yield runtime.sse({"type": "done", "content": "must not happen"})

    runtime.start(run, source())
    await asyncio.wait_for(ready.wait(), 2)
    async with factory() as db:
        result = await runtime.stop(db, run.user_id, run.id)
    assert result["status"] == "stopped"
    assert child_stopped.is_set()
    assert result["can_resume"] is False
    assert result["uncertain_tools"] == ["submit_order"]
    with pytest.raises(HTTPException, match="409"):
        await reserve(factory, session=run.session_id, user=run.user_id, resumed_from=run.id)


async def test_restart_expires_only_stale_run_and_restores_partial_answer(factory):
    stale = await reserve(factory)
    live = await reserve(factory)
    await runtime.append(stale.id, stale.user_id, [{"type": "text_delta", "content": "已完成分析"}])
    async with factory() as db:
        row = await runtime.owned(db, stale.user_id, stale.id)
        row.heartbeat_at = runtime.now() - timedelta(seconds=60)
        row.owner = "dead-process"
        await db.commit()
    async with factory() as db:
        restored = await runtime.latest(db, stale.user_id, stale.session_id)
        assert restored.status == "interrupted"
        assert runtime.describe(restored)["can_resume"]
        assert (await db.get(Message, stale.assistant_message_id)).content == "已完成分析"
    assert (await current(factory, live)).status == "running"
    with pytest.raises(asyncio.CancelledError):
        await runtime.append(stale.id, stale.user_id, [{"type": "text_delta", "content": "late"}])


async def test_duplicate_turn_is_rejected_and_resume_carries_completed_results(factory):
    first = await reserve(factory)
    with pytest.raises(HTTPException, match="409"):
        await reserve(factory, session=first.session_id, user=first.user_id)
    await runtime.append(first.id, first.user_id, [
        {"type": "tool_call", "id": "a", "name": "write", "arguments": {"path": "a"}},
        {"type": "tool_result", "tool_call_id": "a", "status": "ok", "preview": "written"},
    ])
    await runtime.finish(first.id, first.user_id, "interrupted")
    second = await reserve(factory, session=first.session_id, user=first.user_id, resumed_from=first.id)
    assert second.request["completed_calls"][call_key("write", {"path": "a"})]["preview"] == "written"
    await runtime.finish(second.id, second.user_id, "completed")
    with pytest.raises(HTTPException, match="409"):
        await reserve(factory, session=first.session_id, user=first.user_id, resumed_from=first.id)


async def test_events_and_mutations_are_owner_scoped(factory):
    run = await reserve(factory)
    other = uuid4()
    async with factory() as db:
        for operation in (runtime.owned(db, other, run.id), runtime.latest(db, other, run.session_id),
                          runtime.stop(db, other, run.id)):
            with pytest.raises(HTTPException, match="404"):
                await operation
    assert "access_revoked" in await anext(runtime.subscribe(run.id, other))


async def test_cursor_replay_has_no_duplicates_and_marks_historical_actions(factory):
    run = await reserve(factory)
    await runtime.append(run.id, run.user_id, [
        {"type": "text_delta", "content": "a"},
        {"type": "ui_action_required", "action_id": "action"},
        {"type": "text_delta", "content": "b"},
    ])
    await runtime.finish(run.id, run.user_id, "interrupted")
    replay = events(await collect(runtime.subscribe(run.id, run.user_id, after=1)))
    assert [item["sequence"] for item in replay if "sequence" in item] == [2, 3]
    assert all(item["replay"] for item in replay if "sequence" in item)
    async with factory() as db:
        assert len((await db.scalars(select(ChatRunEvent))).all()) == 3


async def test_adjacent_deltas_are_coalesced_across_a_boundary(factory):
    run = await reserve(factory)
    await runtime.append(run.id, run.user_id, [
        {"type": "text_delta", "content": "a"},
        {"type": "text_delta", "content": "b"},
        {"type": "tool_call", "id": "t", "name": "write", "arguments": {}},
        {"type": "text_delta", "content": "c"},
        {"type": "text_delta", "content": "d"},
    ])
    async with factory() as db:
        rows = list((await db.scalars(
            select(ChatRunEvent).order_by(ChatRunEvent.sequence)
        )).all())
    assert [row.payload["type"] for row in rows] == ["text_delta", "tool_call", "text_delta"]
    assert rows[0].payload["content"] == "ab"
    assert rows[2].payload["content"] == "cd"


async def test_finish_persists_text_streamed_after_the_last_boundary(factory):
    run = await reserve(factory)
    for index in range(5):
        await runtime.append(run.id, run.user_id, [
            {"type": "text_delta", "content": str(index)},
        ])
    await runtime.finish(run.id, run.user_id, "interrupted")
    async with factory() as db:
        message = await db.get(Message, run.assistant_message_id)
        assert message.content == "01234"


async def test_generation_error_marks_failed_and_keeps_partial_text(factory):
    run = await reserve(factory)

    async def source():
        yield runtime.sse({"type": "text_delta", "content": "partial"})
        raise RuntimeError("provider disconnected")

    runtime.start(run, source())
    task = runtime._workers[run.id]
    await task
    row = await current(factory, run)
    assert row.status == "failed"
    assert row.snapshot["content"] == "partial"
    assert runtime.describe(row)["can_resume"]


@pytest.mark.parametrize("langfuse_enabled", [False, True])
@pytest.mark.parametrize("stop_run", [False, True])
async def test_real_chat_route_disconnect_then_reconnect(factory, monkeypatch, langfuse_enabled, stop_run):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from agent_platform.core.agent import AgentStep
    from agent_platform.db import connection
    from agent_platform.db.models import LLMModel, LLMProvider
    from agent_platform.interface.routes import chat
    from agent_platform.llm import LLMMessage
    from agent_platform.storage import chat_attachments

    # Both history loading and the current turn construct attachment storage.
    # Keep the real route/history logic, but isolate this text-only test from MinIO.
    object_storage = Mock(spec=chat_attachments.ObjectStorage)
    monkeypatch.setattr(chat_attachments, "ObjectStorage", lambda: object_storage)

    async with factory().bind.begin() as conn:
        for model in (LLMProvider, LLMModel):
            await conn.run_sync(model.__table__.create)
    user = SimpleNamespace(id=uuid4(), tenant_id=uuid4())
    sid = uuid4()
    async with factory() as db:
        db.add(Session(id=sid, user_id=user.id, title="test"))
        await db.commit()
    ready, release = asyncio.Event(), asyncio.Event()
    calls = []

    class FakeLoop:
        provider = SimpleNamespace(model="test")
        max_iterations = 10

        async def run(self, **kwargs):
            calls.append(kwargs)
            yield 'tool_call:c:write_file:{"path":"report.md"}'
            yield 'tool_result:c:write_file:ok:"saved"'
            ready.set()
            await release.wait()
            yield "text_delta:done"
            yield AgentStep(step=1, done=True, final_output="done")

    monkeypatch.setattr(chat, "get_session_factory", lambda: factory)
    monkeypatch.setattr(connection, "get_session_factory", lambda: factory)
    langfuse = Mock()
    monkeypatch.setattr(chat, "get_langfuse_client", lambda: langfuse if langfuse_enabled else None)
    monkeypatch.setattr(chat, "propagate_attributes", lambda **kwargs: nullcontext())
    for name, value in {
        "load_chat_agent": None, "generate_session_title": "", "load_pet_chat_context": None,
        "refresh_mcp_tools_for_agent": None,
        "_resolve_workspace": (None, None),
        "prepare_context": ([LLMMessage(role="user", content="write report")], None),
        "_update_context_summary": None,
    }.items():
        monkeypatch.setattr(chat, name, AsyncMock(return_value=value))
    from agent_platform.core.chat import load_conversation_history
    plan = SimpleNamespace(provider_type="openai", allow_images=False, build_loop=AsyncMock(return_value=FakeLoop()),
                           build_prompt=AsyncMock(return_value="system"), load_history=load_conversation_history)
    monkeypatch.setattr(chat.ChatExecutionService, "prepare", AsyncMock(return_value=plan))
    monkeypatch.setattr(chat, "_filter_tools_by_agent", Mock(return_value=([], [])))
    monkeypatch.setattr(chat, "_fire_memory_extraction", Mock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(tool_executor=Mock())))
    async with factory() as db:
        response = await chat.chat_stream(chat.ChatRequest(session_id=sid, message="write report"), request, user, db)
        assert not db.in_transaction()
        chat.generate_session_title.assert_called_once_with("write report", user.tenant_id, user.id)
    await asyncio.wait_for(ready.wait(), 2)
    # Closing the actual response iterator must not propagate cancellation to AgentLoop.
    assert json.loads((await anext(response.body_iterator))[6:])["type"] == "run"
    await response.body_iterator.aclose()
    async with factory() as db:
        info = await chat.latest_chat_run(sid, user, db)
    assert info["status"] == "running"
    run_id = next(iter(runtime._workers))
    worker = runtime._workers[run_id]
    if stop_run:
        async with factory() as db:
            stopped = await chat.stop_chat_run(run_id, user, db)
        assert stopped["status"] == "stopped"
    else:
        release.set()
    await worker
    if langfuse_enabled:
        langfuse.start_observation.return_value.end.assert_called_once_with()
    langfuse.flush.assert_not_called()
    langfuse.shutdown.assert_not_called()
    async with factory() as db:
        final = await chat.watch_chat_run(run_id, user, db, after=0)
    replay = events(await collect(final.body_iterator))
    assert len(calls) == 1
    if stop_run:
        assert replay[-1]["type"] == "run_status"
        assert replay[-1]["status"] == "stopped"
    else:
        assert next(e for e in replay if e["type"] == "done")["content"] == "done"
    async with factory() as db:
        messages = list((await db.scalars(select(Message).where(Message.session_id == sid))).all())
        assert [m.role for m in messages].count("user") == 1
        assistant = next(m for m in messages if m.role == "assistant")
        assert assistant.content == ("" if stop_run else "done")
        assert assistant.tool_calls[0]["result"]["preview"] == "saved"
    assert object_storage.mock_calls == []


async def test_resume_reuses_completed_tool_instead_of_executing_again(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from agent_platform.core import agent as agent_module
    from agent_platform.core.task_scope import completed_calls
    from agent_platform.llm import LLMChunk, ToolCall

    monkeypatch.setattr(agent_module, "_resolve_tenant_id", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_module, "_resolve_agent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_module, "get_recorder", Mock(return_value=Mock()))
    monkeypatch.setattr(agent_module, "get_hook_manager", Mock(return_value=Mock()))
    calls = []

    async def stream(messages, tools=None):
        calls.append(messages[:])
        if len(calls) == 1:
            yield LLMChunk(type="tool_call_start", tool_call=ToolCall(
                id="new-id", name="submit_order", arguments={},
            ), argument_delta='{"amount": 1}')
        else:
            yield LLMChunk(type="text_delta", content="continued")
        yield LLMChunk(type="done")

    executor = Mock(execute=AsyncMock())
    loop = agent_module.AgentLoop(execution_tenant_id=uuid4(), provider=Mock(model="test", stream=stream), tool_executor=executor)
    token = completed_calls.set({call_key("submit_order", {"amount": 1}): {"status": "ok", "preview": "order 123"}})
    try:
        output = [e async for e in loop.run(user_input="continue", user_id=uuid4(), session_id=uuid4(),
                                           conversation_history=[], tools=[])]
    finally:
        completed_calls.reset(token)
    executor.execute.assert_not_called()
    assert 'tool_result:new-id:submit_order:ok:"order 123"' in output
    assert any(m.role == "tool" and m.content == "order 123" for m in calls[1])


async def test_shutdown_before_worker_first_step_persists_interruption(factory):
    run = await reserve(factory)

    async def source():
        raise AssertionError("shutdown must not start execution")
        yield ""  # pragma: no cover

    runtime.start(run, source())
    await runtime.shutdown()
    assert (await current(factory, run)).status == "interrupted"


async def test_completed_event_survives_crash_before_terminal_commit(factory):
    run = await reserve(factory)
    await runtime.append(run.id, run.user_id, [{"type": "done", "content": "complete"}])
    async with factory() as db:
        row = await runtime.owned(db, run.user_id, run.id)
        row.heartbeat_at = runtime.now() - timedelta(seconds=60)
        await db.commit()
    async with factory() as db:
        restored = await runtime.latest(db, run.user_id, run.session_id)
        assert restored.status == "completed"
        assert not runtime.describe(restored)["can_resume"]


async def test_session_history_recovers_legacy_action_order_without_rewriting_messages(factory):
    from types import SimpleNamespace

    from agent_platform.db.models import Tenant, TenantMembership, User
    from agent_platform.interface.routes.sessions import get_session
    run = await reserve(factory)
    # Recover the tenant that was pinned when this run was admitted.
    tenant_id = UUID(run.request["_execution_tenant_id"])
    async with factory.kw["bind"].begin() as connection:
        for model in (Tenant, User, TenantMembership):
            await connection.run_sync(model.__table__.create)
    async with factory() as db:
        (await db.get(Session, run.session_id)).tenant_id = tenant_id
        db.add_all([
            Tenant(id=tenant_id, name="test", slug="test"),
            User(id=run.user_id, tenant_id=tenant_id, username="test", email="test@example.test", password_hash="unused"),
            TenantMembership(user_id=run.user_id, tenant_id=tenant_id),
        ])
        await db.commit()
    old = [{"id": "thinking-0", "content": "先搜索"}, {"id": "thinking-1", "content": "再读取"}]
    async with factory() as db:
        message = await db.get(Message, run.assistant_message_id)
        message.reasoning = old
        message.tool_calls = [{"id": "a", "name": "web_search", "arguments": {}}]
        for sequence, payload in enumerate([
            {"type": "thinking", "content": "先搜索"},
            {"type": "tool_call", "id": "a", "name": "web_search", "arguments": {}},
            {"type": "thinking", "content": "再读取"},
        ], 1):
            db.add(ChatRunEvent(run_id=run.id, user_id=run.user_id, sequence=sequence, payload=payload))
        await db.commit()
    async with factory() as db:
        detail = await get_session(run.session_id, SimpleNamespace(id=run.user_id, tenant_id=tenant_id), db)
        assert [c['tool_call_index'] for c in detail.messages[0].reasoning] == [0, 1]
        assert not db.dirty
    async with factory() as db:
        message = await db.get(Message, run.assistant_message_id)
        assert message.reasoning == old


async def test_pruned_run_stream_reaches_terminal_status(factory):
    first = await reserve(factory)
    await runtime.append(first.id, first.user_id, [{"type": "text_delta", "content": "ok"}])
    await runtime.finish(first.id, first.user_id, "completed")
    for _ in range(2):
        later = await reserve(factory, session=first.session_id, user=first.user_id)
        await runtime.finish(later.id, later.user_id, "completed")
    replay = events(await asyncio.wait_for(collect(runtime.subscribe(first.id, first.user_id)), 2))
    assert [event["type"] for event in replay] == ["run", "run_status"]
    assert replay[-1]["status"] == "completed"


async def test_delegated_tokens_batch_into_one_event(factory):
    run = await reserve(factory)
    async def source():
        for _ in range(8):
            yield runtime.sse({"type": "delegation_text_delta", "delegation_id": "child", "content": "x"})
        yield runtime.sse({"type": "done", "content": "ok"})
    await runtime.produce(run, source())
    result = events(await collect(runtime.subscribe(run.id, run.user_id)))
    assert [e["content"] for e in result if e["type"] == "delegation_text_delta"] == ["xxxxxxxx"]


async def test_confirmation_reply_routes_across_workers_once(factory, monkeypatch):
    from types import SimpleNamespace

    from agent_platform.core import run_confirmations
    from agent_platform.core.confirmation import ConfirmationManager
    from agent_platform.interface.routes.confirmations import get_pending_confirmations

    owner = ConfirmationManager()
    run = await reserve(factory)
    card = owner.create_confirmation(str(run.session_id), str(run.user_id), "which?", "free_input")
    await runtime.append(run.id, run.user_id, [{
        "type": "confirmation_required", "confirmation_id": card.id, "question": card.question,
        "mode": card.mode, "created_at": card.created_at.isoformat(), "context": {"timeout_seconds": 300},
    }])
    monkeypatch.setattr(run_confirmations, "confirmation_manager", ConfirmationManager())
    reply = {"status": "approved", "user_input": "yes"}
    async with factory() as db:
        assert [item.id for item in await get_pending_confirmations(
            run.session_id, SimpleNamespace(id=run.user_id), db,
        )] == [card.id]
        assert not await run_confirmations.submit(db, uuid4(), card.id, reply)
        assert await run_confirmations.submit(db, run.user_id, card.id, reply)
        with pytest.raises(HTTPException, match="409"):
            await run_confirmations.submit(db, run.user_id, card.id, reply)
    assert card.response is None
    monkeypatch.setattr(run_confirmations, "confirmation_manager", owner)
    current_run = await current(factory, run)
    assert not run_confirmations.pending(current_run)
    run_confirmations.deliver(current_run)
    assert (await owner.wait_for_response(card.id)).response == reply


async def test_history_paging_uses_stable_order_and_refreshes_images(factory, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from urllib.parse import parse_qs, urlsplit

    from fastapi import HTTPException

    from agent_platform.core import session_access
    from agent_platform.core.signed_urls import verify_resource_token
    from agent_platform.interface.routes import sessions

    monkeypatch.setattr(session_access, "authorize_session", AsyncMock())
    owner, sid = uuid4(), uuid4()
    key = f"chat-attachments/{owner}/{sid}/image.png"
    metadata = {"key": key, "url": "expired", "mime": "image/png", "size": 5, "filename": "image.png"}
    async with factory() as db:
        db.add(Session(id=sid, user_id=owner))
        for role in ("assistant", "assistant", "user", "user", "user"):
            db.add(Message(session_id=sid, user_id=owner, role=role, content=role, attachments=[metadata],
                           created_at=datetime(2020, 1, 1, tzinfo=UTC)))
        await db.commit()
    user = SimpleNamespace(id=owner)
    async with factory() as db:
        all_rows = (await sessions.get_session(sid, user, db)).messages
        last = await sessions.get_session(sid, user, db, 2)
        previous = await sessions.get_session(sid, user, db, 2, last.messages[0].id)
        first = await sessions.get_session(sid, user, db, 2, previous.messages[0].id)
        assert last.has_more_messages and previous.has_more_messages and not first.has_more_messages
        assert [m.id for m in first.messages + previous.messages + last.messages] == [m.id for m in all_rows]
        url = last.messages[0].attachments[0].url
        assert verify_resource_token(parse_qs(urlsplit(url).query)["t"][0], key)
        assert (await db.get(Message, last.messages[0].id)).attachments[0]["url"] == "expired"
        with pytest.raises(HTTPException, match="422"):
            await sessions.get_session(sid, user, db, 1, uuid4())
    for flag in (True, False):
        async with factory() as db:
            await sessions.update_session(sid, sessions.SessionUpdate(is_pinned=flag, is_archived=flag), user, db)
            await db.commit()
        async with factory() as db:
            history = await sessions.get_session(sid, user, db, 1)
            assert history.is_pinned is flag and history.is_archived is flag


@pytest.mark.parametrize("action", ["clear", "delete", "command"])
async def test_history_removal_protects_active_run_and_clears_replay(factory, monkeypatch, action):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from agent_platform.core import session_access
    from agent_platform.db.models import ChannelSessionMapping
    from agent_platform.interface.commands.handlers.session import cmd_delete
    from agent_platform.interface.routes import agent_api, sessions

    monkeypatch.setattr(session_access, "authorize_session", AsyncMock())
    async with factory.kw["bind"].begin() as connection:
        await connection.run_sync(ChannelSessionMapping.__table__.create)
    run = await reserve(factory)
    user = SimpleNamespace(id=run.user_id, tenant_id=uuid4())

    async def remove(db):
        if action == "clear":
            return await agent_api.clear_session(run.session_id, user, db)
        if action == "delete":
            return await sessions.delete_session(run.session_id, user, db)
        return await cmd_delete(SimpleNamespace(db=db, user_id=str(user.id), tenant_id=user.tenant_id,
                                                args={"id": str(run.session_id)}))

    async with factory() as db:
        if action == "command":
            assert "停止后台任务" in (await remove(db)).content
        else:
            with pytest.raises(HTTPException, match="409"):
                await remove(db)
    async with factory() as db:
        (await db.get(ChatRun, run.id)).status = "completed"
        db.add(ChatRunEvent(run_id=run.id, sequence=1, user_id=user.id, payload={"type": "text", "content": "old"}))
        await db.commit()
    async with factory() as db:
        await remove(db)
        await db.commit()
    async with factory() as db:
        assert (await db.get(Session, run.session_id) is not None) == (action == "clear")
        assert await db.get(ChatRun, run.id) is None
        assert await db.get(Message, run.assistant_message_id) is None
        assert not (await db.scalars(select(ChatRunEvent))).all()
        if action == "clear":
            await remove(db)
        elif action == "command":
            assert not (await remove(db)).data
        else:
            with pytest.raises(HTTPException, match="404"):
                await remove(db)


async def test_committed_confirmation_survives_deadline_before_next_heartbeat(factory, monkeypatch):
    from agent_platform.core import run_confirmations
    from agent_platform.core.confirmation import ConfirmationManager

    monkeypatch.setattr(run_confirmations, "get_session_factory", lambda: factory)
    owner = ConfirmationManager()
    run = await reserve(factory)
    card = owner.create_confirmation(str(run.session_id), str(run.user_id), "Approve?", "approve")
    await runtime.append(run.id, run.user_id, [{
        "type": "confirmation_required", "confirmation_id": card.id, "question": card.question,
        "mode": card.mode, "created_at": card.created_at.isoformat(), "context": {"timeout_seconds": 5},
    }])
    monkeypatch.setattr(run_confirmations, "confirmation_manager", ConfirmationManager())
    async with factory() as db:
        assert await run_confirmations.submit(db, run.user_id, card.id, {"status": "approved"})
    # The reply is committed, but the producer has not polled since submission.
    card.created_at -= timedelta(seconds=card.timeout_seconds + 1)
    token = run_confirmations.current_web_run.set(run.id)
    monkeypatch.setattr(run_confirmations, "confirmation_manager", owner)
    try:
        assert (await run_confirmations.wait_for_reply(card)).response == {"status": "approved"}
    finally:
        run_confirmations.current_web_run.reset(token)


async def test_delete_command_does_not_recreate_messages_in_current_session(factory, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent_platform.core import session_access
    from agent_platform.db.models import ChannelSessionMapping
    from agent_platform.interface.routes import chat

    uid, sid = uuid4(), uuid4()
    user = SimpleNamespace(id=uid, tenant_id=uuid4(), role="user")
    monkeypatch.setattr(session_access, "authorize_session", AsyncMock(return_value=user.tenant_id))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    async with factory.kw["bind"].begin() as connection:
        await connection.run_sync(ChannelSessionMapping.__table__.create)
    async with factory(autoflush=False) as db:
        db.add(Session(id=sid, user_id=uid, tenant_id=user.tenant_id))
        await db.commit()
        stream = await chat._handle_command_stream(chat.ChatRequest(session_id=sid, message=f"/delete {sid}"),
                                                   request, user, db)
        result = [json.loads(frame[6:]) async for frame in stream.body_iterator]
        assert result[0]["data"]["deleted_session_id"] == str(sid)
    async with factory() as db:
        assert await db.get(Session, sid) is None
        assert not (await db.scalars(select(Message).where(Message.session_id == sid))).all()


@pytest.mark.postgres
async def test_concurrent_confirmation_submissions_admit_one_reply(db_session, monkeypatch):
    from unittest.mock import AsyncMock

    from agent_platform.core import run_confirmations

    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(runtime, "get_session_factory", lambda: factory)
    monkeypatch.setattr(runtime, "authorize_session", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(runtime.notifier, "publish", AsyncMock())
    run = await reserve(factory)
    key = str(uuid4())
    await runtime.append(run.id, run.user_id, [{
        "type": "confirmation_required", "confirmation_id": key, "question": "Approve?",
        "mode": "approve", "created_at": runtime.now().isoformat(), "context": {"timeout_seconds": 60},
    }])
    async def submit(answer):
        async with factory() as db:
            return await run_confirmations.submit(db, run.user_id, key, {"status": answer})
    try:
        outcomes = await asyncio.gather(submit("approved"), submit("rejected"), return_exceptions=True)
        assert sum(result is True for result in outcomes) == 1
        assert sum(isinstance(result, HTTPException) and result.status_code == 409 for result in outcomes) == 1
    finally:
        await runtime.finish(run.id, run.user_id, "stopped")
