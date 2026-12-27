"""Exercise stream tickets and writer arbitration through the public ASGI routes."""

import asyncio
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from redis.exceptions import ConnectionError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.websockets import WebSocketDisconnect

from agent_platform.auth.dependencies import get_execution_user
from agent_platform.cloud_browser import service, viewer
from agent_platform.db.connection import get_db
from agent_platform.db.models import (
    Agent,
    CloudBrowserProfile,
    CloudBrowserSession,
    Session,
    Tenant,
    TenantMembership,
    User,
)


@pytest.fixture
def stream_server(monkeypatch):
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("redis-server required for an isolated stream ticket store")

    user = SimpleNamespace(id=uuid4(), credential_version=3)
    session = SimpleNamespace(
        id=uuid4(), tenant_id=uuid4(), status="ready", control="agent", control_epoch=13,
        run_id=uuid4(), handoff_id=None, bound_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    open_roles = []
    disconnected = []
    user_access = True
    db_delay = SimpleNamespace(seconds=0, started=threading.Event())
    upstream_options = SimpleNamespace(drop_writer_lease=False)

    async def owned_session(db, session_id, user_id):
        if not user_access or (session_id, user_id) != (session.id, user.id):
            raise HTTPException(403)
        return session

    def revoke_access():
        nonlocal user_access
        user_access = False

    async def viewer_disconnected(session_id, user_id, epoch):
        disconnected.append((session_id, user_id, epoch))

    class DB:
        async def execute(self, statement, params):
            assert str(statement) == "SELECT set_config('app.current_user_id', :uid, true)"
            assert params == {"uid": str(user.id)}

        async def scalar(self, statement):
            if db_delay.seconds:
                db_delay.started.set()
            await asyncio.sleep(db_delay.seconds)
            return session if user_access else None

    class Upstream:
        def __init__(self):
            self.frames = asyncio.Queue()
            self.frames.put_nowait(b"RFB 003.008\n")

        async def recv(self):
            return await self.frames.get()

        async def send(self, data):
            self.frames.put_nowait(data)

    @asynccontextmanager
    async def upstream(session_id, epoch, role):
        assert session_id == str(session.id)
        assert epoch == session.control_epoch
        open_roles.append(role)
        if upstream_options.drop_writer_lease:
            await redis.delete(viewer._writer_key(session.id))
        yield Upstream()

    @asynccontextmanager
    async def factory():
        yield DB()

    app = FastAPI()
    app.include_router(viewer.router)
    app.dependency_overrides[get_execution_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: DB()
    monkeypatch.setattr(service, "owned_session", owned_session)
    monkeypatch.setattr(service, "current_node_id", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(service, "viewer_disconnected", viewer_disconnected, raising=False)
    monkeypatch.setattr(viewer, "get_session_factory", lambda: factory)
    monkeypatch.setattr(viewer, "get_runtime", lambda: SimpleNamespace(enabled=True, open_stream=upstream))
    monkeypatch.setattr(viewer, "_CHECK_SECONDS", 0.05)

    @app.post("/revoke")
    async def revoke():
        await viewer.revoke(session.id, session.control_epoch)

    with tempfile.TemporaryDirectory(prefix="agent-platform-rfb-", dir="/tmp") as directory:
        socket_file = f"{directory}/redis.sock"
        process = subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", socket_file,
             "--save", "", "--appendonly", "no", "--dir", directory],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            with Redis(unix_socket_path=socket_file) as probe:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        assert probe.ping()
                        break
                    except ConnectionError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)

            redis = AsyncRedis(unix_socket_path=socket_file, decode_responses=True)
            monkeypatch.setattr(viewer, "_client", redis)

            @app.post("/close-redis")
            async def close_redis():
                await redis.aclose()

            with TestClient(app, base_url="https://browser.example:8443") as client:
                yield SimpleNamespace(
                    client=client, session=session, origin="https://browser.example:8443",
                    opened=open_roles, disconnected=disconnected, revoke_access=revoke_access,
                    db_delay=db_delay, upstream_options=upstream_options,
                )
                assert client.post("/close-redis").status_code == 200
        finally:
            process.terminate()
            process.wait(timeout=5)


def issue(server, role, origin=None):
    return server.client.post(
        f"/api/cloud-browser/sessions/{server.session.id}/streams",
        headers={"Origin": origin or server.origin},
        json={"role": role, "control_epoch": server.session.control_epoch},
    )


def connect(server, path, **headers):
    return server.client.websocket_connect(
        f"wss://browser.example:8443{path}",
        headers={"Origin": server.origin, **headers}, subprotocols=["binary"],
    )


def test_stream_ticket_scope_and_single_use(stream_server):
    server = stream_server
    assert issue(server, "view", "https://browser.example").status_code == 403
    assert issue(server, "view", "https://other.example:8443").status_code == 403
    assert issue(server, "control").status_code == 409
    response = issue(server, "view")
    assert response.status_code == 200
    path = response.json()["path"]
    cookie = response.headers["set-cookie"]
    assert ":8443" not in path and "?" not in path
    assert f"Path={path}" in cookie
    assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=20"))

    # Same path with an incorrect cookie may not consume the valid ticket.
    with pytest.raises(WebSocketDisconnect), connect(server, path, cookie=f"{viewer._COOKIE}=incorrect"):
        pass
    with pytest.raises(WebSocketDisconnect), connect(server, path, Origin="https://other.example:8443"):
        pass
    with connect(server, path) as socket:
        assert socket.accepted_subprotocol == "binary"
        assert socket.receive_bytes() == b"RFB 003.008\n"
        socket.send_bytes(b"client packet")
        assert socket.receive_bytes() == b"client packet"
    assert server.opened == ["view"]
    with pytest.raises(WebSocketDisconnect), connect(server, path):
        pass
    assert server.disconnected == []


def test_control_writer_exclusive_and_revocation_waits_for_disconnect(stream_server, monkeypatch):
    server = stream_server
    log = Mock()
    monkeypatch.setattr(viewer, "logger", log)
    monkeypatch.setattr(viewer, "_RELAY_CHECK_TIMEOUT", 2.0)
    server.session.control = "human"
    assert issue(server, "view").status_code == 409
    first = issue(server, "control").json()["path"]
    second = issue(server, "control").json()["path"]
    with connect(server, first) as socket:
        assert socket.receive_bytes() == b"RFB 003.008\n"
        with pytest.raises(WebSocketDisconnect), connect(server, second):
            pass
        assert server.disconnected == []
        server.db_delay.seconds = 4.0
        assert server.db_delay.started.wait(timeout=1)
        started_at = time.monotonic()
        assert server.client.post("/revoke").status_code == 200
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_bytes()
        assert closed.value.code == 1008
        assert time.monotonic() - started_at < 1.0
    server.db_delay.seconds = 0
    assert server.opened == ["control"]
    assert len(server.disconnected) == 1
    log.info.assert_any_call(
        "Cloud browser stream stopped stage=%s category=%s status=%s", "relay", "cloud_browser_revocation_notice", 403,
    )
    # Even if the session transition has yet to be recorded, this epoch is
    # fenced and will never reopen with a fresh cookie.
    after_disconnect = issue(server, "control").json()["path"]
    with pytest.raises(WebSocketDisconnect), connect(server, after_disconnect):
        pass


def test_open_view_rechecks_object_access(stream_server, monkeypatch):
    server = stream_server
    log = Mock()
    monkeypatch.setattr(viewer, "logger", log)
    path = issue(server, "view").json()["path"]
    with connect(server, path) as socket:
        assert socket.receive_bytes() == b"RFB 003.008\n"
        server.revoke_access()
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_bytes()
        assert closed.value.code == 1008
    log.info.assert_called_once_with(
        "Cloud browser stream stopped stage=%s category=%s status=%s",
        "relay", "cloud_browser_authorization_revoked", 403,
    )


def test_preview_keeps_existing_view_stream_and_issues_view_tickets_only(stream_server):
    server = stream_server
    path = issue(server, "view").json()["path"]
    with connect(server, path) as socket:
        assert socket.receive_bytes() == b"RFB 003.008\n"
        server.session.status = "preview"
        assert issue(server, "control").status_code == 409
        preview_path = issue(server, "view").json()["path"]
        with connect(server, preview_path) as preview:
            assert preview.receive_bytes() == b"RFB 003.008\n"
        socket.send_bytes(b"RFB frame request")
        assert socket.receive_bytes() == b"RFB frame request"
        server.session.expires_at = datetime.now(UTC)
        assert issue(server, "view").status_code == 409
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_bytes()
        assert closed.value.code == 1008
    assert server.opened == ["view", "view"]


def test_handshake_rejects_previous_epoch(stream_server, monkeypatch):
    server = stream_server
    path = issue(server, "view").json()["path"]
    server.session.control_epoch += 1
    log = Mock()
    monkeypatch.setattr(viewer, "logger", log)
    with pytest.raises(WebSocketDisconnect), connect(server, path):
        pass
    assert server.opened == []
    log.info.assert_called_once_with(
        "Cloud browser stream stopped stage=%s category=%s status=%s", "authorize_before_claim", "denied", 403,
    )


def test_control_handshake_gives_each_authorization_its_own_deadline(stream_server, monkeypatch):
    server = stream_server
    server.session.control = "human"
    server.db_delay.seconds = 0.16
    monkeypatch.setattr(viewer, "_CHECK_TIMEOUT", 0.27)
    path = issue(server, "control").json()["path"]
    with connect(server, path) as socket:
        assert socket.receive_bytes() == b"RFB 003.008\n"
    assert server.opened == ["control"]


def test_control_handshake_rejects_writer_lease_lost_while_opening_upstream(stream_server):
    server = stream_server
    server.session.control = "human"
    server.upstream_options.drop_writer_lease = True
    path = issue(server, "control").json()["path"]
    with pytest.raises(WebSocketDisconnect), connect(server, path):
        pass
    assert server.opened == ["control"]


def test_relay_stays_open_across_slow_successful_reauthorization(stream_server, monkeypatch):
    server = stream_server
    server.db_delay.seconds = 0.16
    monkeypatch.setattr(viewer, "_CHECK_TIMEOUT", 0.27)
    monkeypatch.setattr(viewer, "_RELAY_CHECK_TIMEOUT", 0.27)
    monkeypatch.setattr(viewer, "_RELAY_DEADLINE_SLACK", 0.02)
    path = issue(server, "view").json()["path"]
    with connect(server, path) as socket:
        assert socket.receive_bytes() == b"RFB 003.008\n"
        # The prior cycle's 0.16s check and the fixed pause leave only
        # 0.11s of the legacy deadline for the next 0.16s check.
        for _ in range(24):
            time.sleep(0.03)
            socket.send_bytes(b"frame request")
            assert socket.receive_bytes() == b"frame request"


def test_relay_fails_closed_when_authorization_check_times_out(stream_server, monkeypatch):
    server = stream_server
    log = Mock()
    monkeypatch.setattr(viewer, "logger", log)
    monkeypatch.setattr(viewer, "_RELAY_CHECK_TIMEOUT", 0.16)
    path = issue(server, "view").json()["path"]
    with connect(server, path) as socket:
        assert socket.receive_bytes() == b"RFB 003.008\n"
        server.db_delay.seconds = 0.3
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_bytes()
        assert closed.value.code == 1011
    log.info.assert_called_once_with("Cloud browser stream stopped stage=%s category=%s", "relay", "TimeoutError")


@pytest.mark.postgres
async def test_stream_authorization_validates_live_tenant_and_revocations(engine, db_session, monkeypatch):
    db = db_session
    tenant = Tenant(id=uuid4(), name="Browser tenant", slug="browser-tenant")
    other = Tenant(id=uuid4(), name="Currently selected", slug="selected")
    user = User(
        id=uuid4(), username="viewer", email="viewer@example.org", password_hash="unused",
        tenant_id=other.id, credential_version=7,
    )
    membership = TenantMembership(tenant_id=tenant.id, user_id=user.id)
    agent = Agent(
        id=uuid4(), name="Browser", tenant_id=tenant.id, visibility="tenant",
        created_by=uuid4(), enabled_tools=["cloud_browser_open"],
    )
    chat = Session(id=uuid4(), user_id=user.id, agent_id=agent.id)
    profile = CloudBrowserProfile(id=uuid4(), user_id=user.id, tenant_id=tenant.id, name="Profile")
    node_id = uuid4()
    monkeypatch.setattr(service, "current_node_id", AsyncMock(return_value=node_id))
    browser = CloudBrowserSession(
        id=uuid4(), user_id=user.id, tenant_id=tenant.id, agent_id=agent.id, chat_session_id=chat.id,
        node_id=node_id,
        request_id=uuid4(), request_digest="fixture", origins=["*"], profile_id=profile.id,
        status="ready", control="human", control_epoch=13, expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db.add_all([tenant, other, user, membership, agent, chat, profile, browser])
    await db.commit()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(viewer, "get_session_factory", lambda: factory)
    ticket = viewer._Ticket(
        user_id=user.id, tenant_id=tenant.id, session_id=browser.id,
        credential_version=7, origin="https://browser.example", role="control", epoch=13,
    )

    await viewer._authorize(ticket)
    for revoked in (
        ticket.model_copy(update={"user_id": uuid4()}),
        ticket.model_copy(update={"tenant_id": other.id}),
        ticket.model_copy(update={"credential_version": 6}),
        ticket.model_copy(update={"epoch": 12}),
        ticket.model_copy(update={"role": "view"}),
    ):
        with pytest.raises(HTTPException) as denied:
            await viewer._authorize(revoked)
        assert denied.value.status_code == 403

    for resource, field, value in (
        (user, "is_active", False),
        (user, "credential_version", 8),
        (tenant, "is_active", False),
        (agent, "is_active", False),
        (agent, "visibility", "private"),
        (agent, "tenant_id", other.id),
        (agent, "enabled_tools", ["cloud_browser_observe"]),
        (chat, "source", "api"),
        (chat, "agent_id", uuid4()),
        (chat, "user_id", uuid4()),
        (profile, "status", "deleted"),
        (profile, "user_id", uuid4()),
        (profile, "tenant_id", other.id),
        (browser, "expires_at", datetime.now(UTC) - timedelta(seconds=1)),
    ):
        original = getattr(resource, field)
        setattr(resource, field, value)
        await db.commit()
        with pytest.raises(HTTPException) as denied:
            await viewer._authorize(ticket)
        assert denied.value.status_code == 403
        setattr(resource, field, original)
        await db.commit()

    agent.visibility = "private"
    agent.created_by = user.id
    browser.profile_id = None
    await db.commit()
    await viewer._authorize(ticket)
    await db.delete(membership)
    await db.commit()
    with pytest.raises(HTTPException) as denied:
        await viewer._authorize(ticket)
    assert denied.value.status_code == 403


@pytest.mark.parametrize(("base_url", "origin", "status"), [
    ("http://127.0.0.1:1717", "http://127.0.0.1:1717", 200),
    ("http://browser.example:1717", "http://browser.example:1717", 403),
    ("http://browser.example:1717", "https://browser.example:1717", 403),
])
def test_remote_http_denied_even_with_untrusted_forwarded_proto(stream_server, base_url, origin, status):
    server = stream_server
    response = server.client.post(
        f"{base_url}/api/cloud-browser/sessions/{server.session.id}/streams",
        headers={"Origin": origin, "X-Forwarded-Proto": "https"},
        json={"role": "view"},
    )
    assert response.status_code == status
    if status == 200:
        assert "Secure" not in response.headers["set-cookie"]
