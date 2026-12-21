"""Permissions across HTTP, live tool dispatch, notifications and background model calls."""

import asyncio
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from agent_platform.auth.jwt_handler import create_access_token
from agent_platform.auth.memberships import set_member_role
from agent_platform.core import metering
from agent_platform.core.execution_scope import bind_execution_scope
from agent_platform.db.connection import get_db
from agent_platform.db.models import (
    Agent,
    AgentTraceLog,
    AuditLog,
    ChannelBinding,
    ChannelConfig,
    CronJob,
    MCPServer,
    RemoteTool,
    Session,
    Tenant,
    TenantMembership,
    TenantUsageDaily,
    User,
    Workspace,
)
from agent_platform.interface import api, bootstrap
from agent_platform.interface.routes import channels, mcp_servers, remote_tools
from agent_platform.tools.executor import ToolExecutor
from agent_platform.tools.mcp.adapter import MCPServerConnection, MCPToolInfo
from agent_platform.tools.mcp.manager import MCPManager
from agent_platform.tools.registry import ToolRegistry
from agent_platform.tools.remote.manager import RemoteToolManager

pytestmark = pytest.mark.postgres


@pytest_asyncio.fixture
async def world(client, db_session, engine, monkeypatch):
    a = Tenant(id=uuid4(), name="Alpha", slug="alpha")
    b = Tenant(id=uuid4(), name="Beta", slug="beta")
    db_session.add_all([a, b])
    users = {}
    for name in ("alice", "bob", "admin", "legacy", "root"):
        role = {"legacy": "admin", "root": "superadmin"}.get(name, "user")
        user = User(
            id=uuid4(),
            username=name,
            email=f"{name}@example.org",
            role=role,
            password_hash="unused",
            tenant_id=a.id,
        )
        users[name] = user
        db_session.add(user)
        if name != "root":
            db_session.add(
                TenantMembership(
                    tenant_id=a.id, user_id=user.id, role="admin" if name == "admin" else "member"
                )
            )
    db_session.add(TenantMembership(tenant_id=b.id, user_id=users["admin"].id, role="member"))
    await db_session.commit()
    factory = async_sessionmaker(engine, expire_on_commit=False)

    # Several management routes commit before notifying live connection managers.
    async def request_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    api.app.dependency_overrides[get_db] = request_session
    monkeypatch.setattr(api, "get_session_factory", lambda: factory)
    monkeypatch.setattr(metering, "get_session_factory", lambda: factory)
    monkeypatch.setattr("agent_platform.db.connection.get_session_factory", lambda: factory)
    monkeypatch.setattr(channels, "_verify_channel_credentials", AsyncMock())
    adapter = SimpleNamespace(send_to_user=AsyncMock(return_value="delivered"))
    manager = SimpleNamespace(
        start_channel=AsyncMock(), stop_channel=AsyncMock(), get_adapter=lambda _: adapter
    )
    monkeypatch.setattr(api.app.state, "channel_connection_manager", manager, raising=False)
    tokens = {
        key: create_access_token(u.id, u.role, u.credential_version) for key, u in users.items()
    }

    async def call(who, method, path, data=None, *, expected=200, tenant=None):
        headers = {"Authorization": "Bearer " + tokens[who]}
        if tenant:
            headers["X-Expected-Tenant-ID"] = str(tenant)
        response = await client.request(method, "/api" + path, json=data, headers=headers)
        assert response.status_code == expected, (path, response.status_code, response.text[:800])
        if response.headers.get("content-type") == "application/zip":
            return response.content
        return response.json() if response.content else None

    return SimpleNamespace(a=a, b=b, users=users, call=call, factory=factory, adapter=adapter)


async def test_profile_switch_no_platform_inheritance_or_legacy_grants(world):
    w = world
    assert (await w.call("admin", "GET", "/settings/profile"))["tenant_role"] == "admin"
    assert (await w.call("legacy", "GET", "/settings/profile"))["platform_role"] == "user"
    for actor in ("legacy", "alice"):
        await w.call(actor, "GET", "/governance/limits", expected=403)
        await w.call(actor, "GET", "/admin/audit-logs/tenant", expected=403)
        await w.call(actor, "GET", "/governance/platform", expected=403)
        await w.call(actor, "GET", "/analytics/summary?scope=tenant", expected=403)
    await w.call("admin", "GET", "/admin/users", expected=403)
    await w.call("admin", "GET", "/analytics/summary?scope=global", expected=403)
    await w.call("root", "GET", "/governance/limits", expected=403)
    summary = await w.call("root", "GET", "/governance/platform")
    assert [(r["name"], r["admins"]) for r in summary] == [("Alpha", 1), ("Beta", 0)]
    updated = await w.call("admin", "PUT", "/settings/active-tenant", {"tenant_id": str(w.b.id)})
    assert updated["tenant_role"] == "member" and "models.manage" not in updated["permissions"]
    await w.call("admin", "GET", "/governance/limits", expected=403)
    await w.call("admin", "POST", "/admin/agents", {"name": "stale"}, tenant=w.a.id, expected=409)
    uid = w.users["admin"].id
    await w.call(
        "root", "PUT", f"/admin/tenants/{w.b.id}/users/{uid}/role", {"role": "admin"}, expected=204
    )
    await w.call("admin", "GET", "/governance/limits")
    await w.call(
        "root", "PUT", f"/admin/tenants/{w.b.id}/users/{uid}/role", {"role": "member"}, expected=409
    )
    await w.call("root", "PUT", f"/admin/users/{uid}", {"is_active": False}, expected=409)


async def test_concurrent_demotions_keep_an_active_administrator(world):
    w = world
    async with w.factory() as db:
        await set_member_role(db, w.a.id, w.users["alice"].id, "admin", w.users["root"].id)
        await db.commit()

    async def demote(uid):
        async with w.factory() as db:
            try:
                await set_member_role(db, w.a.id, uid, "member", w.users["root"].id)
                await db.commit()
                return 204
            except HTTPException as error:
                return error.status_code

    results = await asyncio.wait_for(
        asyncio.gather(*(demote(w.users[who].id) for who in ("alice", "admin"))), timeout=5
    )
    assert sorted(results) == [204, 409]


async def new_agent(w, who, **data):
    return await w.call(who, "POST", "/admin/agents", {"name": who + " assistant", **data})


async def new_channel(w, who, agent_id, **data):
    return await w.call(
        who,
        "POST",
        "/channels",
        {
            "name": who + " bot",
            "mode": "websocket",
            "agent_id": agent_id,
            "app_id": who + "-app",
            "app_secret": "test-credential",
            **data,
        },
        expected=201,
    )


async def test_personal_agents_and_channels_shared_use_never_grants_configuration(world):
    w = world
    alice = await new_agent(w, "alice", system_prompt="private prompt")
    assert alice["visibility"] == "private" and alice["can_edit"]
    await w.call(
        "alice",
        "POST",
        "/admin/agents",
        {
            "name": "team",
            "tenant_owned": True,
            "visibility": "tenant",
        },
        expected=403,
    )
    for who in ("bob", "admin"):
        assert await w.call(who, "GET", "/admin/agents") == []
    channel = await new_channel(w, "alice", alice["id"])
    assert channel["visibility"] == "private" and "test-credential" not in str(channel)
    for who in ("bob", "admin"):
        assert await w.call(who, "GET", "/channels") == []
        assert await w.call(who, "GET", "/channels/available") == []
        await w.call(who, "DELETE", "/channels/" + channel["id"], expected=404)
    await w.call("alice", "PUT", "/admin/agents/" + alice["id"], {"visibility": "tenant"})
    bob_view = (await w.call("bob", "GET", "/admin/agents"))[0]
    assert not bob_view["can_edit"] and not bob_view.get("system_prompt")
    await w.call(
        "bob",
        "POST",
        "/channels",
        {
            "name": "bob",
            "mode": "websocket",
            "agent_id": alice["id"],
            "app_id": "id",
            "app_secret": "secret",
        },
        expected=404,
    )
    await w.call("admin", "PUT", "/admin/agents/" + alice["id"], {"name": "changed"}, expected=403)
    await w.call("bob", "POST", "/agents/" + alice["id"] + "/versions", {}, expected=403)
    await w.call("alice", "POST", "/agents/" + alice["id"] + "/versions", {}, expected=201)
    assert not (await w.call("bob", "GET", "/agents/" + alice["id"] + "/api-doc"))["can_publish"]
    await w.call("admin", "PATCH", "/governance/limits", {"agent_api_enabled": False})
    await w.call("alice", "POST", "/agents/" + alice["id"] + "/versions", {}, expected=403)
    await w.call("alice", "PUT", "/channels/" + channel["id"], {"visibility": "tenant"})
    option = (await w.call("bob", "GET", "/channels/available"))[0]
    assert not {"channel_key", "app_id", "extra_config", "app_secret", "agent_id"}.intersection(
        option
    )
    assert await w.call("bob", "GET", "/channels/available?bound_only=true") == []
    assert await w.call("bob", "GET", "/channels") == []
    personal = await new_agent(w, "bob")
    assert (await new_channel(w, "bob", personal["id"]))["id"] != channel["id"]


async def test_notification_pins_one_personal_binding_and_unbind_cannot_redirect(world):
    w = world
    agent = await new_agent(w, "admin", tenant_owned=True, visibility="tenant")
    channel = await new_channel(w, "admin", agent["id"], tenant_owned=True, visibility="tenant")
    cid = UUID(channel["id"])
    async with w.factory() as db:
        bindings = [
            ChannelBinding(
                id=uuid4(),
                tenant_id=w.a.id,
                user_id=w.users[who].id,
                channel_id=cid,
                external_id=external,
            )
            for who, external in (("alice", "a1"), ("alice", "a2"), ("bob", "b"))
        ]
        db.add_all(bindings)
        await db.commit()
    payload = {
        "name": "report",
        "message": "private",
        "agent_id": agent["id"],
        "cron_expr": "0 7 * * *",
        "channel_id": str(cid),
    }
    await w.call("alice", "POST", "/cron-jobs", payload, expected=403)
    await w.call(
        "alice",
        "POST",
        "/cron-jobs",
        {**payload, "channel_binding_id": str(bindings[2].id)},
        expected=403,
    )
    created = await w.call(
        "alice",
        "POST",
        "/cron-jobs",
        {**payload, "channel_binding_id": str(bindings[1].id)},
        expected=201,
    )
    bob = await w.call("bob", "POST", "/cron-jobs", payload, expected=201)
    assert bob["channel_binding_id"] == str(bindings[2].id)
    async with w.factory() as db:
        job = await db.get(CronJob, UUID(created["id"]))
        assert await bootstrap.push_cron_result_to_channel(api.app, db, job, "report")
        assert w.adapter.send_to_user.await_args.args[0] == "a2"
        await db.commit()
        await w.call("alice", "DELETE", "/channel-bindings/" + str(bindings[1].id), expected=204)
        assert not await bootstrap.push_cron_result_to_channel(api.app, db, job, "report")
        assert w.adapter.send_to_user.await_count == 1
    await w.call("admin", "GET", "/cron-jobs/" + created["id"], expected=404)
    await w.call("admin", "DELETE", "/channels/" + str(cid), expected=409)


async def test_dataset_grant_scoped_one_time_and_no_private_links_at_publication(world):
    w = world
    assignment = {
        "tenant_id": str(w.a.id),
        "user_id": str(w.users["alice"].id),
        "dataset_id": "alpha_docs",
    }
    body = {"name": "Docs", "dataset_id": assignment["dataset_id"]}
    await w.call("admin", "POST", "/admin/dataset-grants", assignment, expected=403)
    await w.call("root", "POST", "/admin/dataset-grants", assignment, expected=204)
    await w.call("bob", "POST", "/admin/knowledge-bases", body, expected=403)
    kb = await w.call("alice", "POST", "/admin/knowledge-bases", body)
    await w.call("alice", "POST", "/admin/knowledge-bases", body, expected=403)
    agent = await new_agent(w, "alice", visibility="tenant", knowledge_base_ids=[kb["id"]])
    await w.call("alice", "POST", "/agents/" + agent["id"] + "/versions", {}, expected=422)
    await w.call("alice", "PUT", "/admin/knowledge-bases/" + kb["id"], {"visibility": "tenant"})
    await w.call("alice", "POST", "/agents/" + agent["id"] + "/versions", {}, expected=201)
    visible = (await w.call("bob", "GET", "/admin/knowledge-bases"))[0]
    assert not visible["can_edit"] and not visible["dataset_id"]
    await w.call(
        "admin", "PUT", "/admin/knowledge-bases/" + kb["id"], {"name": "changed"}, expected=403
    )


async def test_governance_limits_and_member_departure_do_not_transfer_personal_resources(world):
    w = world
    agent = await new_agent(w, "alice", visibility="tenant")
    bot = await new_channel(w, "alice", agent["id"])
    limits = await w.call("admin", "PATCH", "/governance/limits", {"active_job_limit": 1})
    assert limits["active_jobs"] == 0 and limits["active_job_limit"] == 1
    job = {
        "name": "alice-private",
        "agent_id": agent["id"],
        "message": "hidden",
        "cron_expr": "0 8 * * *",
    }
    item = await w.call("alice", "POST", "/cron-jobs", job, expected=201)
    await w.call("alice", "POST", "/cron-jobs", {**job, "name": "next"}, expected=409)
    uid = w.users["alice"].id
    resources = await w.call("admin", "GET", "/governance/resources?owner_id=" + str(uid))
    assert {r["kind"] for r in resources["items"]} == {"agent", "channel", "cron"}
    assert "alice-private" not in str(resources) and "hidden" not in str(resources)
    assert "alice bot" not in str(resources) and bot["channel_key"] not in str(resources)
    suspend = {"reason": "test", "suspended": True}
    path = "/governance/resources/cron/" + item["id"] + "/suspension"
    await w.call("bob", "PUT", path, suspend, expected=403)
    await w.call("admin", "PUT", path, suspend, expected=204)
    await w.call("alice", "POST", "/cron-jobs/" + item["id"] + "/run", expected=409)
    await w.call("alice", "PUT", "/cron-jobs/" + item["id"], {"is_active": True}, expected=409)
    await w.call("admin", "PUT", path, {**suspend, "suspended": False}, expected=204)
    assert not (await w.call("alice", "GET", "/cron-jobs/" + item["id"]))["is_active"]
    await w.call("alice", "PUT", "/cron-jobs/" + item["id"], {"is_active": True})
    await w.call("admin", "DELETE", f"/admin/tenants/{w.a.id}/users/{uid}", expected=204)
    await w.call("alice", "GET", "/channels", expected=403)
    assert (await w.call("alice", "GET", "/settings/profile"))["permissions"] == []
    assert await w.call("admin", "GET", "/admin/agents") == []
    async with w.factory() as db:
        assert (await db.get(Agent, UUID(agent["id"]))).created_by == uid
        assert (await db.get(ChannelConfig, UUID(bot["id"]))).status == "disabled"
        assert not (await db.get(CronJob, UUID(item["id"]))).is_active
    assert api.app.state.channel_connection_manager.stop_channel.await_count == 1
    events = (await w.call("admin", "GET", "/admin/audit-logs/tenant"))["items"]
    assert {e["action"] for e in events} >= {
        "cron.suspend",
        "cron.release",
        "tenant.limits",
        "membership.remove",
    }
    assert all(e["tenant_id"] == str(w.a.id) and "client" not in e["details"] for e in events)


async def test_connection_catalog_and_dispatch_with_revocation(world, monkeypatch):
    w = world
    registry = ToolRegistry()
    remote, mcp = RemoteToolManager(registry), MCPManager()
    executor = ToolExecutor(registry, None, mcp_manager=mcp, remote_manager=remote)
    for attr, value in (
        ("remote_manager", remote),
        ("mcp_manager", mcp),
        ("tool_executor", executor),
    ):
        monkeypatch.setattr(api.app.state, attr, value, raising=False)

    async def connect(conn):
        conn._connected = True
        conn.session = SimpleNamespace()
        conn.tools = [MCPToolInfo("lookup", "Sample")]

    monkeypatch.setattr(MCPServerConnection, "connect", connect)
    monkeypatch.setattr(MCPServerConnection, "disconnect", AsyncMock())
    mcp_data = {
        "name": "Example",
        "transport_type": "sse",
        "url": "https://192.0.2.5/mcp",
        "headers": {"X-Token": "test-value"},
    }
    remote_data = {
        "name": "read_item",
        "label": "Lookup",
        "description": "query",
        "method": "POST",
        "url_template": "https://192.0.2.5/item/{item}",
        "headers": {"X-Token": "test-value"},
    }
    await w.call(
        "alice",
        "POST",
        "/admin/mcp-servers",
        {**mcp_data, "url": "http://127.0.0.1/mcp"},
        expected=422,
    )
    await w.call(
        "alice",
        "POST",
        "/admin/remote-tools",
        {**remote_data, "url_template": "https://{host}/"},
        expected=422,
    )
    monkeypatch.setattr(mcp_servers, "validate_connection_url", AsyncMock())
    monkeypatch.setattr(remote_tools, "validate_connection_url", AsyncMock())
    server = await w.call("alice", "POST", "/admin/mcp-servers", mcp_data)
    tool = await w.call("alice", "POST", "/admin/remote-tools", remote_data, expected=201)
    assert "test-value" not in str([server, tool])
    assert not await w.call("bob", "GET", "/tools")
    assert not await w.call("admin", "GET", "/admin/mcp-servers")
    assert not await w.call("admin", "GET", "/admin/remote-tools")
    bob = await w.call("bob", "POST", "/admin/remote-tools", remote_data, expected=201)
    assert bob["name"] != tool["name"]
    names = {server["tool_prefix"] + "lookup", tool["name"]}
    assert {item["name"] for item in await w.call("alice", "GET", "/tools")} == names
    for resource, endpoint in ((tool, "/admin/remote-tools/"), (server, "/admin/mcp-servers/")):
        await w.call("alice", "PUT", endpoint + resource["id"], {"visibility": "tenant"})
        await w.call("admin", "DELETE", endpoint + resource["id"], expected=404)
        view = (await w.call("admin", "GET", endpoint.rstrip("/")))[0]
        assert not view["can_edit"] and not view["headers"] and "192.0.2.5" not in str(view)
    assert {row["name"] for row in await w.call("bob", "GET", "/tools")} == names | {bob["name"]}
    uid = w.users["bob"].id
    with bind_execution_scope(uid, w.a.id):
        assert await executor._authorize_mcp_tool(
            server["tool_prefix"] + "lookup", str(uid)
        ) == UUID(server["id"])
        assert (await executor._authorize_remote_tool(tool["name"], str(uid))).id == UUID(
            tool["id"]
        )
        async with w.factory() as db:
            for model, data in ((RemoteTool, tool), (MCPServer, server)):
                entry = await db.get(model, UUID(data["id"]))
                assert str(entry.headers).find("test-value") == -1
                entry.visibility = "private"
            await db.commit()
        from agent_platform.tools.executor import SecurityError

        with pytest.raises(SecurityError):
            await executor._authorize_mcp_tool(server["tool_prefix"] + "lookup", str(uid))
        with pytest.raises(SecurityError):
            await executor._authorize_remote_tool(tool["name"], str(uid))
        assert {row["name"] for row in await w.call("bob", "GET", "/tools")} == {bob["name"]}
    # A different worker must discard old connections and re-register only active tenants.
    other_remote, other_mcp = RemoteToolManager(ToolRegistry()), MCPManager()
    await bootstrap.reconcile_integrations(w.factory, other_mcp, other_remote)
    assert UUID(server["id"]) in other_mcp.configured_ids()
    assert other_remote.is_remote_tool(tool["name"])
    await w.call("root", "PUT", f"/admin/tenants/{w.a.id}", {"is_active": False})
    await bootstrap.reconcile_integrations(w.factory, other_mcp, other_remote)
    assert not other_mcp.configured_ids() and not other_remote.list_all_tools()
    await w.call("root", "PUT", f"/admin/tenants/{w.a.id}", {"is_active": True})
    await bootstrap.reconcile_integrations(w.factory, other_mcp, other_remote)
    assert UUID(server["id"]) in other_mcp.configured_ids()
    assert other_remote.is_remote_tool(tool["name"])
    await other_mcp.shutdown()


async def test_observation_redaction_and_tenant_metered_usage(world):
    w = world
    uid = w.users["alice"].id
    tid = w.a.id
    sid, trace_id = uuid4(), uuid4()
    async with w.factory() as db:
        db.add_all(
            [
                AuditLog(
                    tenant_id=tid,
                    action="tenant.limits",
                    resource="/sensitive",
                    details={
                        "before": {"name": "sensitive", "active_job_limit": 2},
                        "after": ["sensitive"],
                        "source": "sensitive",
                        "reason": "sensitive",
                    },
                ),
                Session(id=sid, tenant_id=tid, user_id=uid, title="sensitive title"),
                AgentTraceLog(trace_id=trace_id, tenant_id=tid, user_id=uid, session_id=sid),
                AgentTraceLog(trace_id=uuid4(), tenant_id=w.b.id, user_id=uid, session_id=sid),
                TenantUsageDaily(
                    tenant_id=w.b.id,
                    user_id=uid,
                    date=metering.today_utc(),
                    model="hidden",
                    total_tokens=500,
                    request_count=1,
                ),
                AuditLog(tenant_id=w.b.id, action="foreign", resource="sensitive"),
            ]
        )
        await db.commit()
    path = "/observability/traces"
    assert (await w.call("alice", "GET", path))["items"][0]["session_title"] == "sensitive title"
    assert not (await w.call("bob", "GET", path))["items"]
    await w.call("bob", "GET", path + "?scope=tenant", expected=403)
    await w.call("admin", "GET", path + "/" + str(trace_id), expected=404)
    other = await w.call("admin", "GET", path + "?scope=tenant")
    assert (
        other["total"] == 1
        and not other["items"][0]["session_id"]
        and "sensitive" not in str(other)
    )
    detail = await w.call("admin", "GET", path + "/" + str(trace_id) + "?scope=tenant")
    assert not {"user_id", "session_id", "tenant_id"}.intersection(detail["trace"])
    assert (await w.call("admin", "GET", "/admin/audit-logs/tenant?action=foreign"))["total"] == 0
    limited = (await w.call("admin", "GET", "/admin/audit-logs/tenant?action=tenant.limits"))[
        "items"
    ][0]
    assert "sensitive" not in str(limited) and limited["details"] == {
        "before": {"active_job_limit": 2}
    }
    await w.call("admin", "PATCH", "/governance/limits", {"monthly_token_limit": 9})

    class Provider:
        model = "mock"
        billing_tenant_id = tid
        billing_user_id = uid

        @metering.meter_complete
        async def complete(self):
            return SimpleNamespace(usage={"prompt_tokens": 2, "completion_tokens": 1})

        @metering.meter_stream
        async def stream(self):
            yield SimpleNamespace(usage=None)
            yield SimpleNamespace(
                usage={"prompt_tokens": 2, "completion_tokens": 4, "total_tokens": 6}
            )

    provider = Provider()
    with bind_execution_scope(uid, tid):
        await provider.complete()
        assert len([chunk async for chunk in provider.stream()]) == 2
        with pytest.raises(metering.QuotaExceededError):
            await provider.complete()
    assert (await w.call("alice", "GET", "/analytics/summary"))["total_tokens"] == 9
    assert (await w.call("bob", "GET", "/analytics/summary"))["total_tokens"] == 0
    assert (await w.call("admin", "GET", "/analytics/summary?scope=tenant"))["total_tokens"] == 9
    assert (await w.call("admin", "GET", "/governance/limits"))["monthly_tokens"] == 9
    summary = await w.call("root", "GET", "/governance/platform")
    assert [r["tokens"] for r in summary] == [9, 500]


async def test_memory_and_versions_stay_in_their_original_tenant(world):
    from datetime import date

    from agent_platform.memory.daily import DailyMemoryService

    w = world
    user_id = w.users["admin"].id
    day = date(2026, 12, 21)
    entry = await w.call(
        "admin", "POST", "/memories", {"layer": "L2", "content": "Alpha"}, expected=201
    )
    key = entry["id"]
    change = (await w.call("admin", "GET", "/memories/changes"))[0]["id"]
    async with w.factory() as db:
        for tenant in (w.a, w.b):
            with bind_execution_scope(user_id, tenant.id):
                await DailyMemoryService.upsert(db, user_id, day, tenant.name)
        await db.commit()
    await w.call("admin", "PUT", "/settings/active-tenant", {"tenant_id": str(w.b.id)})
    assert (await w.call("admin", "GET", "/memories"))["total"] == 0
    assert await w.call("admin", "GET", "/memories/changes") == []
    assert await w.call("admin", "GET", "/memories/search?q=*") == []
    assert [m["content"] for m in await w.call("admin", "GET", "/memories/daily")] == ["Beta"]
    await w.call("admin", "GET", f"/memories/{key}/versions", expected=404)
    await w.call("admin", "POST", f"/memories/changes/{change}/undo", expected=404)
    await w.call("admin", "PUT", f"/memories/{key}", {"content": "changed"}, expected=404)
    assert (await w.call("admin", "POST", "/memories/batch-delete", {"ids": [key]}))["deleted"] == 0
    await w.call("admin", "PUT", "/settings/active-tenant", {"tenant_id": str(w.a.id)})
    assert (await w.call("admin", "GET", f"/memories/{key}"))["content"] == "Alpha"
    assert [m["content"] for m in await w.call("admin", "GET", "/memories/daily")] == ["Alpha"]


async def test_platform_creation_and_tenant_pause_are_independent_of_ui_membership(world):
    w = world
    created = await w.call(
        "root",
        "POST",
        "/admin/tenants",
        {"name": "Gamma", "slug": "gamma", "admin_username": "bob"},
        expected=201,
    )
    members = await w.call("root", "GET", f"/admin/tenants/{created['id']}/users")
    assert [(m["username"], m["role"]) for m in members] == [("bob", "admin")]
    assert created["is_active"] and created["users_count"] == 1
    empty = await w.call(
        "root", "POST", "/admin/tenants", {"name": "Delta", "slug": "delta"}, expected=201
    )
    assert not empty["is_active"]
    await w.call("root", "PUT", f"/admin/tenants/{empty['id']}", {"is_active": True}, expected=409)
    agent = await new_agent(w, "alice")
    channel = await new_channel(w, "alice", agent["id"])
    await w.call("root", "PUT", f"/admin/tenants/{w.a.id}", {"is_active": False})
    api.app.state.channel_connection_manager.stop_channel.assert_awaited_once_with(
        UUID(channel["id"])
    )
    await w.call("alice", "GET", "/channels", expected=403)
    assert (await w.call("root", "GET", "/settings/profile"))["permissions"] == ["platform.manage"]
    await w.call("root", "PUT", f"/admin/tenants/{w.a.id}", {"is_active": True})
    assert (await w.call("alice", "GET", "/channels"))[0]["id"] == channel["id"]


async def test_only_empty_tenants_can_be_deleted_after_members_leave(world):
    w = world
    await w.call("root", "DELETE", f"/admin/tenants/{w.a.id}", expected=409)
    empty = await w.call(
        "root", "POST", "/admin/tenants", {"name": "Empty", "slug": "empty"}, expected=201
    )
    await w.call("root", "DELETE", f"/admin/tenants/{empty['id']}", expected=204)
    retired = await w.call(
        "root", "POST", "/admin/tenants", {"name": "Former", "slug": "former"}, expected=201
    )
    async with w.factory() as db:
        db.add(
            Workspace(
                tenant_id=UUID(retired["id"]),
                user_id=w.users["bob"].id,
                name="Retained",
                slug="retained",
            )
        )
        await db.commit()
    await w.call("root", "DELETE", f"/admin/tenants/{retired['id']}", expected=409)
    async with w.factory() as db:
        assert await db.get(Tenant, UUID(retired["id"])) is not None


async def test_title_model_and_provider_are_tenant_bound(world):
    from agent_platform.core.auto_title import resolve_utility_model
    from agent_platform.db.models import LLMModel, LLMProvider

    w = world
    provider = LLMProvider(id=uuid4(), tenant_id=w.a.id, name="p", provider_type="openai")
    models = [
        LLMModel(id=uuid4(), tenant_id=tid, provider_id=provider.id, name=str(i), model_name=str(i))
        for i, tid in enumerate([w.a.id, w.b.id])
    ]
    async with w.factory() as db:
        db.add_all([provider, *models])
        await db.commit()
    await w.call("root", "GET", "/admin/system-config/auto-title")
    await w.call("admin", "GET", "/admin/system-config/auto-title", expected=403)
    await w.call(
        "admin", "PATCH", "/governance/limits", {"title_model_id": str(models[1].id)}, expected=422
    )
    result = await w.call(
        "admin", "PATCH", "/governance/limits", {"title_model_id": str(models[0].id)}
    )
    assert result["title_model_id"] == str(models[0].id)
    async with w.factory() as db:
        assert (await resolve_utility_model(db, w.a.id)).id == models[0].id
        assert await resolve_utility_model(db, w.b.id) is None
        (await db.get(LLMProvider, provider.id)).is_active = False
        await db.commit()
        assert await resolve_utility_model(db, w.a.id) is None


async def test_skill_sharing_grants_use_only_within_one_tenant(world, monkeypatch):
    w = world
    monkeypatch.setattr("agent_platform.interface.routes.skills._get_storage", lambda: None)
    skill = await w.call(
        "alice",
        "POST",
        "/skills",
        {
            "name": "organize-reports",
            "description": "整理报告",
            "content": "按时间顺序列出每一条进展，最后列出待确认的问题。",
        },
        expected=201,
    )
    path = "/skills/" + skill["id"]
    assert skill["can_edit"] and not skill["is_public"]
    await w.call("admin", "GET", path, expected=404)
    await w.call("alice", "PUT", path, {"expected_version": 1, "is_public": True})
    for actor in ("admin", "bob"):
        visible = await w.call(actor, "GET", path)
        assert visible["content"] == skill["content"] and not visible["can_edit"]
        assert visible["provenance"] == {}
        await w.call(actor, "PUT", path, {"expected_version": 2, "is_public": False}, expected=404)
        await w.call(actor, "GET", path + "/versions", expected=404)
        await w.call(actor, "DELETE", path, expected=404)
    await w.call("admin", "PUT", "/settings/active-tenant", {"tenant_id": str(w.b.id)})
    await w.call("admin", "GET", path, expected=404)


async def test_workspace_and_legacy_exports_remain_owner_only(world, monkeypatch):
    from agent_platform.db.models import Skill, Workspace
    from agent_platform.workspaces.identity import sandbox_owner
    from agent_platform.workspaces.service import WorkspaceService

    w = world
    uid = w.users["admin"].id
    monkeypatch.setattr("agent_platform.interface.routes.skills._get_storage", lambda: None)
    legacy = Workspace(id=uuid4(), user_id=uid, slug="default", name="Old", is_default=True)
    old_skill = Skill(
        id=uuid4(), user_id=uid, name="Archive", content="Historical content", is_public=True
    )
    async with w.factory() as db:
        db.add_all([legacy, old_skill])
        await db.commit()
        a = await WorkspaceService.get_or_create_default(db, uid, tenant_id=w.a.id)
        b = await WorkspaceService.get_or_create_default(db, uid, tenant_id=w.b.id)
        await db.commit()
    assert len({a.slug, b.slug, legacy.slug}) == 3
    assert sandbox_owner(uid, w.a.id) != sandbox_owner(uid, w.b.id)
    assert [i["id"] for i in await w.call("admin", "GET", "/workspaces")] == [str(a.id)]
    assert [i["id"] for i in await w.call("admin", "GET", "/workspaces?include_archive=true")] == [
        str(a.id),
        str(legacy.id),
    ]
    await w.call("admin", "DELETE", "/workspaces/" + str(legacy.id), expected=404)
    await w.call("bob", "GET", "/workspaces/" + str(legacy.id), expected=404)
    assert [item["id"] for item in await w.call("admin", "GET", "/skills/archive")] == [
        str(old_skill.id)
    ]
    assert not await w.call("bob", "GET", "/skills/archive")
    data = await w.call("admin", "GET", f"/skills/{old_skill.id}/download")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert any(b"Historical content" in archive.read(name) for name in archive.namelist())
    await w.call("admin", "GET", f"/skills/{old_skill.id}", expected=404)
    await w.call("bob", "GET", f"/skills/{old_skill.id}/download", expected=404)
    assert (await w.call("admin", "GET", "/skills"))["total"] == 0
    await w.call("admin", "PUT", "/settings/active-tenant", {"tenant_id": str(w.b.id)})
    assert [i["id"] for i in await w.call("admin", "GET", "/workspaces")] == [str(b.id)]
    await w.call("admin", "GET", "/workspaces/" + str(a.id), expected=404)
    await w.call("admin", "POST", "/sessions", {"workspace_id": str(a.id)}, expected=404)
    await w.call("admin", "POST", "/sessions", {"workspace_id": str(legacy.id)}, expected=404)
    async with w.factory() as db:
        assert (await db.get(Workspace, legacy.id)).tenant_id is None
        assert (await db.get(Skill, old_skill.id)).tenant_id is None


async def test_login_refresh_and_bootstrap_with_no_tenant_membership(world, monkeypatch):
    from agent_platform.auth.password import async_hash_password
    from agent_platform.manage import bootstrap_superadmin

    w = world
    monkeypatch.setattr("agent_platform.core.throttle.exceeded", AsyncMock(return_value=False))
    monkeypatch.setattr("agent_platform.core.throttle.clear_counter", AsyncMock())
    async with w.factory() as db:
        root = await db.get(User, w.users["root"].id)
        with pytest.raises(ValueError):
            await bootstrap_superadmin(db, "legacy", "must not overwrite")
        root.role = "user"
        root.password_hash = await async_hash_password("Test-Fake-Password-1!")
        await db.commit()
    login = {"username_or_email": "root", "password": "Test-Fake-Password-1!"}
    await w.call("root", "POST", "/auth/login", login, expected=403)
    async with w.factory() as db:
        await bootstrap_superadmin(db, "root", "test-installation")
        await db.commit()
        assert not await db.get(TenantMembership, (w.a.id, w.users["root"].id))
    tokens = await w.call("root", "POST", "/auth/login", login)
    assert (
        await w.call("root", "POST", "/auth/refresh", {"refresh_token": tokens["refresh_token"]})
    )["access_token"]
    await w.call("root", "GET", "/channels", expected=403)


async def test_unscoped_chat_is_a_personal_read_only_transcript(world):
    from agent_platform.db.models import Message

    w = world
    uid, sid = w.users["admin"].id, uuid4()
    async with w.factory() as db:
        db.add_all(
            [
                Session(id=sid, user_id=uid, title="Old"),
                Session(user_id=uid, title="Private", browser_private=True),
                Session(user_id=uid, source="room"),
                Session(user_id=uid, title="New", tenant_id=w.a.id),
                Message(session_id=sid, user_id=uid, role="user", content="Question"),
                Message(session_id=sid, user_id=uid, role="tool", content="Hidden"),
                Message(session_id=sid, user_id=uid, role="assistant", content="Answer"),
            ]
        )
        await db.commit()
    assert [row["title"] for row in await w.call("admin", "GET", "/sessions")] == ["New"]
    await w.call("admin", "PUT", "/settings/active-tenant", {"tenant_id": str(w.b.id)})
    assert await w.call("admin", "GET", "/sessions") == []
    assert [row["id"] for row in await w.call("admin", "GET", "/sessions/archive")] == [str(sid)]
    assert await w.call("alice", "GET", "/sessions/archive") == []
    for actor in ("alice", "root"):
        await w.call(actor, "GET", f"/sessions/archive/{sid}", expected=404)
    exported = await w.call("admin", "GET", f"/sessions/archive/{sid}")
    assert {m["content"] for m in exported["messages"]} == {"Question", "Answer"}
    await w.call("admin", "PATCH", f"/sessions/{sid}", {"title": "Retag"}, expected=403)
    await w.call(
        "admin",
        "POST",
        "/chat/stream",
        {"session_id": str(sid), "message": "/whoami"},
        expected=403,
    )
    async with w.factory() as db:
        assert (await db.get(Session, sid)).tenant_id is None


async def test_hook_and_published_version_revocation_applies_to_queued_events(world, monkeypatch):
    from agent_platform.db.models import AgentVersion, Hook
    from agent_platform.hooks import dispatcher
    from agent_platform.hooks.manager import HookDef, HookManager, authorized_hooks

    w = world
    tid, uid = w.a.id, w.users["alice"].id
    agent = await new_agent(w, "alice", visibility="tenant")
    aid = UUID(agent["id"])
    await w.call("alice", "POST", f"/agents/{aid}/versions", {}, expected=201)
    manager = HookManager()
    monkeypatch.setattr("agent_platform.hooks.manager.get_session_factory", lambda: w.factory)
    execute = AsyncMock(return_value=dispatcher.ActionResult(status="success"))
    monkeypatch.setattr(dispatcher, "execute", execute)
    common = {"action_type": "webhook", "name": "Hook", "event": "SessionStart"}
    personal = Hook(tenant_id=tid, created_by=uid, scope="agent", agent_id=aid, **common)
    team = Hook(tenant_id=tid, created_by=w.users["admin"].id, scope="tenant", **common)
    platform = Hook(created_by=w.users["root"].id, scope="global", **common)
    async with w.factory() as db:
        db.add_all(
            [
                personal,
                team,
                platform,
                Hook(tenant_id=w.b.id, created_by=w.users["admin"].id, scope="tenant", **common),
                Hook(
                    tenant_id=tid,
                    created_by=w.users["bob"].id,
                    scope="agent",
                    agent_id=aid,
                    **common,
                ),
                Hook(created_by=w.users["admin"].id, scope="global", **common),
            ]
        )
        await db.commit()
        assert set(await db.scalars(authorized_hooks())) == {personal, team, platform}
    ctx = {"tenant_id": str(tid), "user_id": str(w.users["bob"].id), "agent_id": str(aid)}
    definition = HookDef.from_row(personal)
    payload = manager._build_payload(definition, "SessionStart", ctx, {"input": "private question"})
    assert "private question" not in str(payload) and not payload["user_id"]
    assert (await manager._deliver(definition, payload, ctx)).status == "success"
    definition.action_type = "sandbox_command"
    assert not manager._matches(definition, ctx)
    definition.action_type = "webhook"
    await w.call("admin", "DELETE", f"/admin/tenants/{tid}/users/{uid}", expected=204)
    assert (await manager._deliver(definition, payload, ctx)).status == "skipped"
    execute.assert_awaited_once()
    async with w.factory() as db:
        from sqlalchemy import select

        assert not (await db.get(Hook, personal.id)).is_enabled
        version = await db.scalar(select(AgentVersion).where(AgentVersion.agent_id == aid))
        assert version and not version.is_active


async def test_account_reactivation_does_not_revalidate_an_old_login(world):
    w = world
    path = f"/admin/users/{w.users['alice'].id}"
    await w.call("alice", "GET", "/settings/profile")
    await w.call("root", "PUT", path, {"is_active": False})
    await w.call("alice", "GET", "/settings/profile", expected=401)
    await w.call("root", "PUT", path, {"is_active": True})
    await w.call("alice", "GET", "/settings/profile", expected=401)
