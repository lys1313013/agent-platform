"""Web execution capability isolation and terminal browser handoffs."""

import json
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from agent_platform.browser.context import BrowserHandoff, CloudBrowserRunContext, cloud_browser_run
from agent_platform.browser.tools import register as register_local_browser
from agent_platform.cloud_browser import profiles, service
from agent_platform.cloud_browser.chat_integration import continuation_context
from agent_platform.cloud_browser.tools import NAMES, handle, register
from agent_platform.core.agent import AgentLoop, AgentStep, ToolContext
from agent_platform.core.chat import filter_tools_by_agent
from agent_platform.core.execution_scope import bind_execution_scope
from agent_platform.interface.routes.chat import ChatRequest
from agent_platform.llm import ToolCall
from agent_platform.tools.builtin import BUILTIN_TOOL_NAMES
from agent_platform.tools.executor import ToolExecutor
from agent_platform.tools.registry import ToolRegistry


def test_browser_request_requires_one_mode_and_bound_chat():
    with pytest.raises(ValidationError, match="互斥"):
        ChatRequest(message="run", session_id=uuid4(), browser_grant_id=uuid4(), cloud_browser_session_id=uuid4())
    with pytest.raises(ValidationError, match="现有会话"):
        ChatRequest(message="run", cloud_browser_session_id=uuid4())
    with pytest.raises(ValidationError, match="现有会话"):
        ChatRequest(message="run", session_id=uuid4(), resume_run_id=uuid4(), cloud_browser_session_id=uuid4())


def test_only_current_browser_mode_tools_are_visible():
    executor = ToolExecutor(registry=ToolRegistry(), sandbox_mgr=None)
    register(executor)
    register_local_browser(executor)
    assert NAMES <= BUILTIN_TOOL_NAMES
    agent = SimpleNamespace(
        id=uuid4(), enabled_tools=[*NAMES, "local_browser_open"], tenant_id=uuid4(),
        knowledge_bases=[], graph_knowledge_bases=[], children=[], mcp_server_ids=[],
    )
    assert filter_tools_by_agent(executor, agent)[0] == []
    assert {tool.name for tool in filter_tools_by_agent(executor, agent, allow_cloud_browser=True)[0]} == NAMES
    assert {tool.name for tool in filter_tools_by_agent(executor, agent, allow_local_browser=True)[0]} == {
        "local_browser_open",
    }
    assert not filter_tools_by_agent(executor, agent, delegation_depth=1, allow_cloud_browser=True)[0]


async def test_browser_handoff_ends_tool_batch_without_later_action(monkeypatch):
    scope = CloudBrowserRunContext(*(uuid4() for _ in range(6)))
    command = AsyncMock(return_value={"status": "waiting_user"})
    monkeypatch.setattr(service, "command", command)
    executor = ToolExecutor(registry=ToolRegistry(), sandbox_mgr=None)
    register(executor)
    loop = AgentLoop(SimpleNamespace(), executor, allowed_tools=NAMES, execution_tenant_id=scope.tenant_id)
    step = AgentStep(step=1, tool_calls=[
        ToolCall("call_help", "cloud_browser_request_help", {"reason": "login"}),
        ToolCall("call_next", "cloud_browser_navigate", {"url": "https://next.example"}),
    ])
    ctx = ToolContext(scope.user_id, scope.chat_session_id)
    token = cloud_browser_run.set(scope)
    try:
        with bind_execution_scope(scope.user_id, scope.tenant_id, agent_id=scope.agent_id):
            with pytest.raises(BrowserHandoff, match="browser_handoff"):
                async with aclosing(loop._execute_step_tools(step, ctx)) as events:
                    async for _ in events:
                        pass
            with bind_execution_scope(scope.user_id, uuid4(), agent_id=scope.agent_id):
                with pytest.raises(HTTPException) as error:
                    await handle("open", {}, str(scope.user_id), str(scope.chat_session_id), tool_call_id="call_open")
                assert error.value.status_code == 403
    finally:
        cloud_browser_run.reset(token)
    command.assert_awaited_once()
    assert command.call_args.args[:5] == (
        scope.browser_id, scope.run_id, scope.user_id, "request_help", {"reason": "login"},
    )


async def test_continuation_observes_same_browser_and_returns_sensitive_page_to_user(monkeypatch):
    browser_id, run_id, user_id = uuid4(), uuid4(), uuid4()
    run = SimpleNamespace(id=run_id, user_id=user_id, request={"cloud_browser_session_id": str(browser_id)})
    command = AsyncMock(return_value={"observation_handle": "new", "text": "fresh"})
    monkeypatch.setattr(service, "command", command)
    context = await continuation_context(run)
    assert '"observation_handle": "new"' in context
    assert command.call_args.args[:5] == (browser_id, run_id, user_id, "observe", {"mode": "sync"})

    command.reset_mock()
    command.side_effect = [HTTPException(403, {"code": "human_required"}), {}]
    with pytest.raises(BrowserHandoff, match="browser_handoff"):
        await continuation_context(run)
    assert command.await_args_list[-1].args[:5] == (browser_id, run_id, user_id, "request_help", {"reason": "login"})


async def test_postgres_handoff_reserves_new_run_under_original_chat_tenant(db_session, monkeypatch):
    from sqlalchemy import delete, select

    from agent_platform.cloud_browser.chat_integration import prepare_continuation
    from agent_platform.cloud_browser.models import CloudBrowserHandoff
    from agent_platform.core import chat_runs
    from agent_platform.core.session_access import authorize_session, visible_sessions
    from agent_platform.db.models import Agent, Message, Session, Tenant, TenantMembership, User

    monkeypatch.setenv("CLOUD_BROWSER_ENABLED", "1")
    node_runtime = SimpleNamespace(enabled=True, node_id=AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(service, "get_runtime", lambda: node_runtime)
    monkeypatch.setattr(profiles, "persistence_available", AsyncMock(return_value=True))
    db = db_session
    home_id, other_id, user_id, chat_id, agent_id = (uuid4() for _ in range(5))
    chat = Session(id=chat_id, user_id=user_id, agent_id=agent_id, source="chat")
    db.add_all([
        Tenant(id=home_id, name="Original", slug=home_id.hex),
        Tenant(id=other_id, name="Selected", slug=other_id.hex),
        User(id=user_id, tenant_id=other_id, username=user_id.hex, email=f"{user_id}@test.invalid",
             password_hash="unused"),
        TenantMembership(user_id=user_id, tenant_id=home_id),
        TenantMembership(user_id=user_id, tenant_id=other_id),
        Agent(id=agent_id, tenant_id=home_id, name="Browser", created_by=user_id, enabled_tools=list(NAMES)),
        chat,
    ])
    await db.commit()
    browser = await service.reserve(db, user_id, chat_id, uuid4(), ["https://example.com"], None)
    browser_id = browser.id
    prior = await chat_runs.reserve(db, user_id, chat_id, {
        "message": "Original task", "cloud_browser_session_id": str(browser_id), "browser_private": True,
    })
    prior_id = prior.id
    await service.bind_run(db, browser_id, chat, prior)
    db.add(Message(session_id=chat_id, user_id=user_id, role="user", content="Original task"))
    assert await authorize_session(db, chat, user_id) == home_id
    assert await db.scalar(visible_sessions(user_id, home_id)) == chat
    assert await db.scalar(visible_sessions(user_id, other_id)) is None

    handoff_id = uuid4()
    browser.status, browser.control, browser.handoff_id = "ready", "waiting_user", handoff_id
    prior.status = "browser_handoff"
    db.add(CloudBrowserHandoff(
        id=handoff_id, session_id=browser_id, source_run_id=prior_id, user_id=user_id,
        epoch=2, reason="login", expires_at=browser.expires_at,
    ))
    await db.commit()

    with pytest.raises(HTTPException) as error:
        await chat_runs.reserve(db, user_id, chat_id, {"message": "New turn"})
    assert error.value.status_code == 409
    await db.rollback()

    browser = await service.owned_session(db, browser_id, user_id)
    handoff = await db.get(CloudBrowserHandoff, handoff_id)
    run = await prepare_continuation(db, None, browser, handoff)
    assert run.resumed_from == prior_id
    assert run.request["_execution_tenant_id"] == str(home_id)
    assert run.request["message"] == "Original task"
    assert (await db.scalars(select(Message).where(Message.session_id == chat_id, Message.role == "user"))).one()
    assert (await db.get(User, user_id)).tenant_id == other_id

    await db.execute(delete(TenantMembership).where(
        TenantMembership.user_id == user_id, TenantMembership.tenant_id == home_id,
    ))
    await db.commit()
    with pytest.raises(HTTPException) as error:
        await chat_runs.authorize_run(db, run)
    assert error.value.status_code == 403


@pytest.mark.parametrize(("operation", "code", "reason"), [
    ("observe", "human_required", "login"),
    ("screenshot", "human_required", "login"),
    ("interact", "human_required", "login"),
    ("navigate", "origin_not_allowed", "site_authorization"),
    ("observe", "origin_not_allowed", "site_authorization"),
])
@pytest.mark.parametrize("can_request_help", [True, False])
async def test_page_restriction_uses_authorized_handoff(monkeypatch, operation, code, reason, can_request_help):
    scope = CloudBrowserRunContext(*(uuid4() for _ in range(6)))
    permission_error = HTTPException(403, "智能体未获准使用此云浏览器工具")
    command = AsyncMock(side_effect=[HTTPException(403, {"code": code}), {} if can_request_help else permission_error])
    monkeypatch.setattr(service, "command", command)
    arguments = {
        "interact": {"action": "click", "ref": "e1", "observation_handle": str(uuid4())},
        "navigate": {"url": "https://other.example"},
    }.get(operation, {})
    token = cloud_browser_run.set(scope)
    try:
        with bind_execution_scope(scope.user_id, scope.tenant_id, agent_id=scope.agent_id):
            if can_request_help:
                with pytest.raises(BrowserHandoff) as signal:
                    await handle(operation, arguments, str(scope.user_id), str(scope.chat_session_id), tool_call_id="c")
                assert signal.value.tool_call_id == "c"
                assert signal.value.tool_name == f"cloud_browser_{operation}"
                assert not signal.value.needs_review
            else:
                with pytest.raises(HTTPException) as error:
                    await handle(operation, arguments, str(scope.user_id), str(scope.chat_session_id), tool_call_id="c")
                assert error.value is permission_error
    finally:
        cloud_browser_run.reset(token)
    assert command.await_count == 2
    assert command.await_args_list[-1].args[:5] == (
        scope.browser_id, scope.run_id, scope.user_id, "request_help", {"reason": reason},
    )


@pytest.mark.parametrize(("operation", "error"), [
    ("observe", HTTPException(403, "本次运行的云浏览器授权已失效")),
    ("observe", HTTPException(403, {"code": "private_ip_blocked"})),
    ("observe", HTTPException(409, {"code": "human_required"})),
    ("open", HTTPException(403, {"code": "human_required"})),
    ("tabs", HTTPException(403, {"code": "origin_not_allowed"})),
])
async def test_other_browser_errors_do_not_trigger_handoff(monkeypatch, operation, error):
    scope = CloudBrowserRunContext(*(uuid4() for _ in range(6)))
    command = AsyncMock(side_effect=error)
    monkeypatch.setattr(service, "command", command)
    token = cloud_browser_run.set(scope)
    try:
        with bind_execution_scope(scope.user_id, scope.tenant_id, agent_id=scope.agent_id):
            with pytest.raises(HTTPException) as failure:
                await handle(operation, {}, str(scope.user_id), str(scope.chat_session_id), tool_call_id="c")
        assert failure.value is error
    finally:
        cloud_browser_run.reset(token)
    command.assert_awaited_once()


@pytest.mark.parametrize(("observation_result", "extra"), [
    ({"observation_handle": "fresh", "title": "Updated page", "text": "Action recorded"},
     {"observation": {"observation_handle": "fresh", "title": "Updated page", "text": "Action recorded"}}),
    (HTTPException(403, "智能体未获准使用此云浏览器工具"), {"observation_status": "unavailable"}),
    (HTTPException(502, {"code": "command_failed"}), {"observation_status": "unavailable"}),
    (HTTPException(403, {"code": "human_required"}), {
        "observation_status": "human_required", "handoff_reason": "login",
    }),
    (HTTPException(403, {"code": "origin_not_allowed"}), {
        "observation_status": "human_required", "handoff_reason": "site_authorization",
    }),
])
async def test_interact_separately_observes_after_success(monkeypatch, observation_result, extra):
    scope = CloudBrowserRunContext(*(uuid4() for _ in range(6)))
    write = {"status": "completed", "tab_id": "current"}
    command = AsyncMock(side_effect=[write, observation_result])
    monkeypatch.setattr(service, "command", command)
    args = {"action": "click", "ref": "e1", "observation_handle": str(uuid4())}
    token = cloud_browser_run.set(scope)
    try:
        with bind_execution_scope(scope.user_id, scope.tenant_id, agent_id=scope.agent_id):
            output = await handle(
                "interact", args, str(scope.user_id), str(scope.chat_session_id), tool_call_id="click",
            )
    finally:
        cloud_browser_run.reset(token)
    assert json.loads(output) == {"status": "completed", "tab_id": "current", **extra}
    assert command.await_count == 2
    write_args, read_args = [call.args for call in command.await_args_list]
    assert write_args[:4] == (scope.browser_id, scope.run_id, scope.user_id, "interact")
    assert read_args == (*write_args[:3], "observe", {"mode": "wait"}, f"after-{write_args[-1]}")


async def test_replayed_interaction_remains_successful_when_observation_cannot_be_replayed(monkeypatch):
    scope = CloudBrowserRunContext(*(uuid4() for _ in range(6)))
    command = AsyncMock(side_effect=[
        {"status": "ok", "replayed": True},
        HTTPException(409, {"code": "cloud_browser_command_succeeded"}),
    ])
    monkeypatch.setattr(service, "command", command)
    token = cloud_browser_run.set(scope)
    try:
        with bind_execution_scope(scope.user_id, scope.tenant_id, agent_id=scope.agent_id):
            output = await handle(
                "interact", {"action": "click", "ref": "e1", "observation_handle": str(uuid4())},
                str(scope.user_id), str(scope.chat_session_id), tool_call_id="click",
            )
    finally:
        cloud_browser_run.reset(token)
    assert json.loads(output) == {"status": "ok", "replayed": True, "observation_status": "unavailable"}
    assert [call.args[3] for call in command.await_args_list] == ["interact", "observe"]
