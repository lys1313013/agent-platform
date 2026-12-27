"""Same-origin, one-use WebSocket access to the private RFB endpoints."""

import asyncio
import hashlib
import logging
import secrets
import time
from contextlib import suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import HTTPConnection
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import WebSocketException

from agent_platform.auth.dependencies import DbSession, ExecutionUser
from agent_platform.cloud_browser.models import CloudBrowserProfile, CloudBrowserSession
from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError, get_runtime
from agent_platform.core.config import settings
from agent_platform.db.connection import get_session_factory
from agent_platform.db.models import Agent, Session, Tenant, TenantMembership, User

router = APIRouter(prefix="/api/cloud-browser")
logger = logging.getLogger("uvicorn.error")
_COOKIE = "agent_platform_cloud_browser_stream"
_TICKET_SECONDS = 20
_CHECK_SECONDS = 1.0
_CHECK_TIMEOUT = 2.0
_RELAY_CHECK_TIMEOUT = 3.0
_RELAY_DEADLINE_SLACK = 0.25
_WRITER_SECONDS = 12
_DISCONNECTED_EPOCH_SECONDS = 3600
_REDIS_PREFIX = "cloud-browser:"
_ROLE_CONTROL = {"view": "agent", "control": "human"}
_RELAY_DENIALS = frozenset({
    "cloud_browser_authorization_revoked",
    "cloud_browser_nonbinary_input",
    "cloud_browser_nonbinary_frame",
    "cloud_browser_relay_deadline",
    "cloud_browser_writer_lease_lost",
    "cloud_browser_revocation_notice",
})
_client: Redis | None = None
_BIND_VIEWER_RLS = text("SELECT set_config('app.current_user_id', :uid, true)")


def _allows_stream(session: CloudBrowserSession, role: Literal["view", "control"]) -> bool:
    return (
        (session.status == "ready" or (session.status == "preview" and role == "view"))
        and session.control == _ROLE_CONTROL[role]
    )


class _NoWireLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn passes its error logger directly to websockets, whose DEBUG
        # records include complete upgrade headers and RFB payloads.
        return record.levelno > logging.DEBUG or "websockets" not in Path(record.pathname).parts


logger.addFilter(_NoWireLogs())

# Compare before consuming so a request with an incorrect cookie cannot burn the real ticket.
_CONSUME = """
local record = redis.call('GET', KEYS[1])
if not record or string.sub(record, 1, 64) ~= ARGV[1] then return false end
redis.call('DEL', KEYS[1])
return string.sub(record, 65)
"""
_EXTEND = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
_CLAIM = """
if redis.call('EXISTS', KEYS[2]) == 1 then return false end
return redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2])
"""
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    if ARGV[2] == '1' then
        redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
    end
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class StreamRequest(BaseModel):
    role: Literal["view", "control"]
    control_epoch: int | None = Field(default=None, ge=0)


class StreamResponse(BaseModel):
    path: str


class _Ticket(BaseModel):
    user_id: UUID
    tenant_id: UUID
    session_id: UUID
    credential_version: int
    origin: str
    role: Literal["view", "control"]
    epoch: int
    standalone: bool = False


def _redis() -> Redis:
    global _client
    if _client is None:
        _client = Redis.from_url(
            settings.redis.url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1,
        )
    return _client


def _origin(connection: HTTPConnection) -> str:
    """Match the browser's Origin to the trusted ASGI scheme and request Host."""
    origins = connection.headers.getlist("origin")
    hosts = connection.headers.getlist("host")
    scheme = {"ws": "http", "wss": "https"}.get(connection.url.scheme, connection.url.scheme)
    if len(origins) != 1 or len(hosts) != 1 or scheme not in {"http", "https"}:
        raise HTTPException(403, "cloud_browser_invalid_origin")
    try:
        supplied = urlsplit(origins[0])
        expected = urlsplit(f"{scheme}://{hosts[0]}")
        for authority in (supplied, expected):
            if (
                not authority.hostname or authority.username is not None
                or authority.path or authority.query or authority.fragment
            ):
                raise ValueError
        default_port = 443 if scheme == "https" else 80
        supplied_port = supplied.port if supplied.port is not None else default_port
        expected_port = expected.port if expected.port is not None else default_port
        if (
            supplied.scheme != scheme or supplied.hostname != expected.hostname
            or supplied_port != expected_port or expected_port == 0
        ):
            raise ValueError
        if scheme == "http" and expected.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError
    except ValueError:
        raise HTTPException(403, "cloud_browser_invalid_origin") from None
    return origins[0]


def _writer_key(session_id: UUID) -> str:
    return f"{_REDIS_PREFIX}writer:{{{session_id}}}"


def _closed_epoch_key(ticket: _Ticket) -> str:
    return f"{_writer_key(ticket.session_id)}:closed:{ticket.epoch}"


def _ticket_digest(cookie: str, origin: str) -> str:
    return hashlib.sha256(f"{cookie}\n{origin}".encode()).hexdigest()


def _revocation_channel(session_id: UUID) -> str:
    return f"{_REDIS_PREFIX}revoke:{session_id}"


async def revoke(session_id: UUID, epoch: int | None = None) -> None:
    """Notify gateways and wait for the old writer to close its upstream socket."""
    redis = _redis()
    key = _writer_key(session_id)
    writer = await redis.get(key)
    await redis.publish(_revocation_channel(session_id), "*" if epoch is None else str(epoch))
    if writer is None or (epoch is not None and not writer.startswith(f"{epoch}:")):
        return
    # Redis expiry also releases a lease held by a dead gateway. Its local
    # deadline forbids additional input before another worker can claim it.
    async with asyncio.timeout(_WRITER_SECONDS + _CHECK_TIMEOUT):
        while await redis.get(key) == writer:
            await asyncio.sleep(0.05)


@router.post("/sessions/{session_id}/streams", response_model=StreamResponse)
async def create_stream(
    session_id: UUID, body: StreamRequest, request: Request, response: Response,
    user: ExecutionUser, db: DbSession,
) -> StreamResponse:
    from agent_platform.cloud_browser.manual import standalone
    from agent_platform.cloud_browser.service import expired, owned_session

    origin = _origin(request)
    if not get_runtime().enabled:
        raise HTTPException(404, "cloud_browser_disabled")
    session = await owned_session(db, session_id, user.id)
    if (
        not _allows_stream(session, body.role)
        or expired(session.expires_at)
        or (body.control_epoch is not None and body.control_epoch != session.control_epoch)
    ):
        raise HTTPException(409, "cloud_browser_stream_not_available")
    ticket = _Ticket(
        user_id=user.id, tenant_id=session.tenant_id, session_id=session.id,
        credential_version=user.credential_version, origin=origin,
        role=body.role, epoch=session.control_epoch, standalone=standalone(session),
    )
    stream_id = uuid4()
    cookie = secrets.token_urlsafe(32)
    path = f"/api/cloud-browser/streams/{stream_id}"
    try:
        stored = await _redis().set(
            f"{_REDIS_PREFIX}ticket:{stream_id}",
            _ticket_digest(cookie, origin) + ticket.model_dump_json(),
            nx=True, ex=_TICKET_SECONDS,
        )
    except RedisError:
        stored = False
    if not stored:
        raise HTTPException(503, "cloud_browser_stream_unavailable")
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        _COOKIE, cookie, max_age=_TICKET_SECONDS, path=path, httponly=True,
        secure=origin.startswith("https://"), samesite="strict",
    )
    return StreamResponse(path=path)


async def _authorize(ticket: _Ticket) -> None:
    from agent_platform.cloud_browser.service import current_node_id, expired

    # Check current authorization in one database snapshot. This runs at
    # every handshake boundary and on the relay's revocation timer.
    membership = select(TenantMembership.user_id).where(
        TenantMembership.tenant_id == CloudBrowserSession.tenant_id,
        TenantMembership.user_id == CloudBrowserSession.user_id,
    ).exists()
    profile = select(CloudBrowserProfile.id).where(
        CloudBrowserProfile.id == CloudBrowserSession.profile_id,
        CloudBrowserProfile.tenant_id == CloudBrowserSession.tenant_id,
        CloudBrowserProfile.user_id == CloudBrowserSession.user_id,
        CloudBrowserProfile.status == "active",
    ).exists()
    authorization = (
        select(CloudBrowserSession)
        .join(Session, Session.id == CloudBrowserSession.chat_session_id)
        .join(Agent, Agent.id == CloudBrowserSession.agent_id)
        .join(Tenant, Tenant.id == CloudBrowserSession.tenant_id)
        .join(User, User.id == CloudBrowserSession.user_id)
        .where(
            CloudBrowserSession.id == ticket.session_id,
            CloudBrowserSession.user_id == ticket.user_id,
            CloudBrowserSession.tenant_id == ticket.tenant_id,
            CloudBrowserSession.node_id == await current_node_id(),
            Session.user_id == CloudBrowserSession.user_id,
            Session.agent_id == CloudBrowserSession.agent_id,
            Session.source.in_(("chat", "pet")),
            Agent.tenant_id == CloudBrowserSession.tenant_id,
            Agent.is_active,
            or_(Agent.visibility == "tenant", Agent.created_by == ticket.user_id),
            Agent.enabled_tools.contains(["cloud_browser_open"]),
            Tenant.is_active,
            User.is_active,
            User.credential_version == ticket.credential_version,
            membership,
            or_(CloudBrowserSession.profile_id.is_(None), profile),
        )
    )
    async with get_session_factory()() as db:
        # This fresh session only uses one transaction. Binding once avoids
        # the transaction-hook and explicit-SET pair used by longer sessions.
        await db.execute(_BIND_VIEWER_RLS, {"uid": str(ticket.user_id)})
        session = await db.scalar(authorization)
        if (
            session is None or not _allows_stream(session, ticket.role)
            or session.control_epoch != ticket.epoch
            or expired(session.expires_at)
        ):
            raise HTTPException(403, "cloud_browser_authorization_revoked")


async def _relay(
    socket: WebSocket, upstream: ClientConnection, ticket: _Ticket, writer: str | None,
) -> None:
    redis = _redis()
    check_window = _CHECK_SECONDS + _RELAY_CHECK_TIMEOUT + _RELAY_DEADLINE_SLACK
    deadline = time.monotonic() + check_window
    key = _writer_key(ticket.session_id)

    async def send_input() -> None:
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return
            data = message.get("bytes")
            if data is None:
                raise HTTPException(403, "cloud_browser_nonbinary_input")
            if time.monotonic() >= deadline:
                raise HTTPException(403, "cloud_browser_relay_deadline")
            # Both roles need the complete RFB protocol. The node's view
            # endpoint, rather than the browser client, disables input.
            await upstream.send(data)

    async def send_frame() -> None:
        while True:
            data = await upstream.recv()
            if not isinstance(data, bytes):
                raise HTTPException(403, "cloud_browser_nonbinary_frame")
            if time.monotonic() >= deadline:
                raise HTTPException(403, "cloud_browser_relay_deadline")
            await socket.send_bytes(data)

    async def monitor() -> None:
        nonlocal deadline
        while True:
            async with asyncio.timeout(_RELAY_CHECK_TIMEOUT):
                await _authorize(ticket)
                if writer is not None and not await redis.eval(
                    _EXTEND, 1, key, writer, str(_WRITER_SECONDS),
                ):
                    raise HTTPException(403, "cloud_browser_writer_lease_lost")
            # Budget the polling sleep and the next authorization from this
            # completed check. Both remain bounded well below the write lease.
            deadline = time.monotonic() + check_window
            await asyncio.sleep(_CHECK_SECONDS)

    async def watch_revocation() -> None:
        async with redis.pubsub(ignore_subscribe_messages=True) as subscription:
            await subscription.subscribe(_revocation_channel(ticket.session_id))
            while True:
                event = await subscription.get_message(timeout=_CHECK_SECONDS)
                if event is not None and event["data"] in {"*", str(ticket.epoch)}:
                    raise HTTPException(403, "cloud_browser_revocation_notice")

    tasks = [asyncio.create_task(work()) for work in (send_input, send_frame, monitor, watch_revocation)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/streams/{stream_id}")
async def stream(socket: WebSocket, stream_id: UUID) -> None:
    from agent_platform.cloud_browser.service import viewer_disconnected

    redis = _redis()
    ticket: _Ticket | None = None
    writer: str | None = None
    rotate_epoch = False
    close_code = 1000
    stage = "origin"
    try:
        origin = _origin(socket)
        stage = "ticket_headers"
        cookie = socket.cookies.get(_COOKIE, "")
        if (
            socket.url.query or not 1 <= len(cookie) <= 128
            or "binary" not in socket.scope.get("subprotocols", [])
        ):
            raise HTTPException(403, "cloud_browser_invalid_ticket")
        stage = "ticket_consume"
        raw = await redis.eval(
            _CONSUME, 1, f"{_REDIS_PREFIX}ticket:{stream_id}",
            _ticket_digest(cookie, origin),
        )
        if raw is None:
            raise HTTPException(403, "cloud_browser_invalid_ticket")
        ticket = _Ticket.model_validate_json(raw)
        if ticket.origin != origin:
            raise HTTPException(403, "cloud_browser_invalid_origin")
        stage = "authorize_before_claim"
        async with asyncio.timeout(_CHECK_TIMEOUT):
            await _authorize(ticket)
        if ticket.role == "control":
            stage = "claim_writer"
            claim = f"{ticket.epoch}:{stream_id}"
            async with asyncio.timeout(_CHECK_TIMEOUT):
                if not await redis.eval(
                    _CLAIM, 2, _writer_key(ticket.session_id), _closed_epoch_key(ticket),
                    claim, str(_WRITER_SECONDS),
                ):
                    raise HTTPException(409, "cloud_browser_control_connected")
                writer = claim
            stage = "authorize_after_claim"
            async with asyncio.timeout(_CHECK_TIMEOUT):
                await _authorize(ticket)
        stage = "open_upstream"
        async with get_runtime().open_stream(str(ticket.session_id), ticket.epoch, ticket.role) as upstream:
            rotate_epoch = True
            stage = "authorize_after_upstream"
            async with asyncio.timeout(_CHECK_TIMEOUT):
                await _authorize(ticket)
                if writer is not None and not await redis.eval(
                    _EXTEND, 1, _writer_key(ticket.session_id), writer, str(_WRITER_SECONDS),
                ):
                    raise HTTPException(403, "cloud_browser_writer_lease_lost")
            stage = "accept_socket"
            await socket.accept(subprotocol="binary")
            stage = "relay"
            await _relay(socket, upstream, ticket, writer)
    except HTTPException as error:
        reason = (
            error.detail
            if stage == "relay" and isinstance(error.detail, str) and error.detail in _RELAY_DENIALS
            else "denied"
        )
        logger.info("Cloud browser stream stopped stage=%s category=%s status=%s", stage, reason, error.status_code)
        close_code = 1008
    except ValidationError:
        logger.info("Cloud browser stream stopped stage=%s category=invalid_ticket", stage)
        close_code = 1008
    except (WebSocketDisconnect, WebSocketException):
        pass
    except CloudBrowserRuntimeError as error:
        logger.info("Cloud browser stream stopped stage=%s category=upstream status=%s", stage, error.status_code)
        # The gateway may have crashed after the worker assigned the only
        # control stream for this epoch. A new holder can rotate after the
        # old Redis lease expires and the worker rejects that spent epoch.
        rotate_epoch = rotate_epoch or bool(
            ticket and ticket.standalone and error.code == "cloud_browser_stream_rejected"
            and error.status_code in {403, 409}
        )
        close_code = 1011
    except (RedisError, SQLAlchemyError, OSError, TimeoutError) as error:
        logger.info("Cloud browser stream stopped stage=%s category=%s", stage, type(error).__name__)
        close_code = 1011
    finally:
        with suppress(RuntimeError, OSError):
            await socket.close(close_code)
        if ticket is not None and writer is not None:
            # Fence this epoch while releasing the socket lease before the
            # service transitions it. Nobody can reconnect in that gap.
            with suppress(RedisError):
                await redis.eval(
                    _RELEASE, 2, _writer_key(ticket.session_id), _closed_epoch_key(ticket),
                    writer, "1" if rotate_epoch else "0", str(_DISCONNECTED_EPOCH_SECONDS),
                )
            if rotate_epoch:
                with suppress(HTTPException, SQLAlchemyError, CloudBrowserRuntimeError, TimeoutError):
                    await viewer_disconnected(ticket.session_id, ticket.user_id, ticket.epoch)
