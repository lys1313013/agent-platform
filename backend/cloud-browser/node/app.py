"""Private, fixed-operation browser node. The Docker socket never reaches any worker."""

import asyncio
import hmac
import json
import logging
import os
import re
import socket
from contextlib import asynccontextmanager, closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import docker
import httpx
from docker.errors import DockerException, NotFound
from egress import parse_dns_servers
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from identity import load_node_id
from profile_store import (
    MAX_ARCHIVE_BYTES,
    PROFILE_DIRNAME,
    ProfileIdentity,
    ProfileStore,
    ProfileStoreError,
)
from pydantic import BaseModel, Field
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

TOKEN = os.environ["CLOUD_BROWSER_NODE_TOKEN"]
if len(TOKEN) < 32:
    raise RuntimeError("CLOUD_BROWSER_NODE_TOKEN must have at least 32 characters")
NAMESPACE = os.environ.get("CLOUD_BROWSER_NAMESPACE", "agent-platform-cloud-browser")
if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", NAMESPACE):
    raise RuntimeError("Invalid browser namespace")
PUBLIC_NETWORK = os.environ.get("CLOUD_BROWSER_EGRESS_NETWORK", "agent-platform-cloud-browser-egress")
EGRESS_DNS = parse_dns_servers(os.environ.get("CLOUD_BROWSER_EGRESS_DNS", ""))
DENY_CIDRS = os.environ.get("CLOUD_BROWSER_DENY_CIDRS", "")
CAPACITY = int(os.environ.get("CLOUD_BROWSER_NODE_CAPACITY", "8"))
MAX_AGE = int(os.environ.get("CLOUD_BROWSER_MAX_AGE_SECONDS", "14400"))
LABEL = "dev.agentplatform.cloud-browser.namespace"
SESSION_LABEL = "dev.agentplatform.cloud-browser.session"
KIND = "dev.agentplatform.cloud-browser.kind"
MAX_FRAME = 16 * 1024 * 1024
STATE = Path(os.getenv("CLOUD_BROWSER_NODE_STATE_DIR", "/var/lib/cloud-browser"))
TERMINAL = STATE / "terminal"
TERMINAL.mkdir(exist_ok=True, parents=True, mode=0o700)
NODE_ID = str(load_node_id(STATE))
NODE_ID_HEADER = "X-Cloud-Browser-Node-ID"
PROFILE_STORE = ProfileStore.from_env()
PROFILE_LABEL = "dev.agentplatform.cloud-browser.profile"
USER_LABEL = "dev.agentplatform.cloud-browser.user"
TENANT_LABEL = "dev.agentplatform.cloud-browser.tenant"
SECCOMP = json.dumps(
    json.loads(Path("/app/chromium-seccomp.json").read_text()), separators=(",", ":")
)
LOG = logging.getLogger("cloud_browser_node")
WIRE_LOG = logging.getLogger("cloud_browser_node.wire")
WIRE_LOG.disabled = True
LOCK = asyncio.Lock()


def fail(code, status=503):
    raise HTTPException(status, detail={"code": code})


def authorized(value):
    return isinstance(value, str) and hmac.compare_digest(
        value.encode(), f"Bearer {TOKEN}".encode()
    )


def ticket(session_id):
    return hmac.new(TOKEN.encode(), f"worker:{session_id}".encode(), "sha256").hexdigest()


def prefix(session_id):
    return f"{NAMESPACE}-{session_id.hex}"


def labelset(session_id, kind):
    return {LABEL: NAMESPACE, SESSION_LABEL: str(session_id), KIND: kind}


def secure_args(session_id, kind):
    return {
        "labels": labelset(session_id, kind),
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges=true"],
        "init": True,
        "user": "10001:10001",
        "log_config": {"type": "none"},
        "restart_policy": {"Name": "no"},
    }


def find(client, session_id, kind):
    try:
        container = client.containers.get(f"{prefix(session_id)}-{kind}")
    except NotFound:
        return None
    if any(container.labels.get(k) != v for k, v in labelset(session_id, kind).items()):
        raise RuntimeError("Existing container name belongs to another workload")
    return container


def get_network(client, session_id):
    try:
        network = client.networks.get(prefix(session_id))
    except NotFound:
        return None
    labels = network.attrs.get("Labels") or {}
    if any(labels.get(k) != v for k, v in labelset(session_id, "network").items()):
        raise RuntimeError("Existing network name belongs to another workload")
    return network


def stop_instance(session_id):
    with closing(docker.from_env(timeout=20)) as client:
        worker = find(client, session_id, "worker")
        if worker is not None:
            worker.remove(force=True, v=True)
        proxy = find(client, session_id, "proxy")
        if proxy is not None:
            proxy.remove(force=True, v=True)
        network = get_network(client, session_id)
        if network is not None:
            # Never detach or remove unrelated containers from a managed network.
            network.reload()
            me = socket.gethostname()
            if any(cid.startswith(me) for cid in (network.attrs.get("Containers") or {})):
                network.disconnect(me, force=True)
            network.remove()


def address(container, network_name):
    container.reload()
    return container.attrs["NetworkSettings"]["Networks"][network_name]["IPAddress"]


def private_network(client, session_id):
    return client.networks.create(
        prefix(session_id),
        driver="bridge",
        internal=True,
        enable_ipv6=False,
        options={"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
        labels=labelset(session_id, "network"),
    )


def profile_of(worker):
    if worker is None or PROFILE_LABEL not in worker.labels:
        return None
    labels = worker.labels
    return ProfileIdentity(
        UUID(labels[TENANT_LABEL]), UUID(labels[USER_LABEL]), UUID(labels[PROFILE_LABEL])
    )


async def load_profile(session_id, identity, epoch, ip):
    snapshot = await asyncio.to_thread(PROFILE_STORE.restore, identity)
    if snapshot is not None:
        response = await app.state.http.post(
            f"http://{ip}:8765/restore-profile",
            params={"epoch": epoch},
            content=snapshot,
            headers={
                "Authorization": f"Bearer {ticket(session_id)}",
                "Content-Type": "application/x-tar",
            },
        )
        if not response.is_success:
            raise RuntimeError("Restore failed")


async def save_profile(session_id, identity, epoch):
    ip = await asyncio.to_thread(worker_address, session_id)
    snapshot = bytearray()
    async with app.state.http.stream(
        "GET",
        f"http://{ip}:8765/export-profile",
        params={"epoch": epoch},
        headers={"Authorization": f"Bearer {ticket(session_id)}"},
    ) as response:
        if not response.is_success:
            # Worker error details are internal fixed codes, not website content.
            error_body = (await response.aread())[:1024]
            code = json.loads(error_body).get("detail", {}).get("code")
            if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,100}", code):
                fail(code, response.status_code)
            response.raise_for_status()
        async for block in response.aiter_bytes(65536):
            if len(snapshot) + len(block) > MAX_ARCHIVE_BYTES:
                raise RuntimeError("Profile exceeds storage limit")
            snapshot.extend(block)
    await asyncio.to_thread(PROFILE_STORE.save, identity, bytes(snapshot))


def provision(session_id, origins, requested_profile):
    if (TERMINAL / str(session_id)).exists():
        fail("cloud_browser_worker_lost", 409)
    try:
        with closing(docker.from_env(timeout=20)) as client:
            worker = find(client, session_id, "worker")
            if worker is not None:
                if worker.status != "running":
                    fail("cloud_browser_worker_lost", 409)
                if profile_of(worker) != requested_profile:
                    fail("cloud_browser_profile_conflict", 409)
                network = get_network(client, session_id)
                if network is None:
                    fail("cloud_browser_worker_lost", 409)
                reconnect_controller(network)
                return address(worker, prefix(session_id))
            if requested_profile is not None and client.containers.list(
                all=True,
                filters={
                    "label": [
                        f"{LABEL}={NAMESPACE}",
                        f"{PROFILE_LABEL}={requested_profile.profile_id}",
                    ]
                },
            ):
                fail("cloud_browser_profile_busy", 409)
            networks = client.networks.list(filters={"label": [f"{LABEL}={NAMESPACE}"]})
            if get_network(client, session_id) is None and len(networks) >= CAPACITY:
                fail("cloud_browser_node_capacity", 429)
            # If the previous node stopped mid-provision, nothing could have been dispatched
            # until the worker existed. Clean only resources owned by this session.
            stop_instance(session_id)
            # Use the running controller image even if its deployment tag has since moved.
            image_id = client.containers.get(socket.gethostname()).attrs["Image"]
            network = private_network(client, session_id)
            reconnect_controller(network)
            network_name = prefix(session_id)
            subnet = network.attrs["IPAM"]["Config"][0]["Subnet"]
            proxy = client.containers.create(
                image_id,
                name=f"{network_name}-proxy",
                command=["python", "/app/egress.py"],
                network=network_name,
                dns=EGRESS_DNS or None,
                mem_limit="128m",
                memswap_limit="128m",
                pids_limit=48,
                nano_cpus=500_000_000,
                environment={
                    "CLOUD_BROWSER_DENY_CIDRS": DENY_CIDRS,
                    "CLOUD_BROWSER_PROXY_BIND_SUBNET": subnet,
                },
                **secure_args(session_id, "proxy"),
            )
            client.networks.get(PUBLIC_NETWORK).connect(proxy)
            proxy.start()
            proxy_ip = address(proxy, network_name)
            args = secure_args(session_id, "worker")
            args["security_opt"].append("seccomp=" + SECCOMP)
            worker_env = {
                "CLOUD_BROWSER_WORKER_TOKEN": ticket(session_id),
                "CLOUD_BROWSER_PROXY": f"http://{proxy_ip}:8080",
                "CLOUD_BROWSER_ORIGINS": json.dumps(origins),
            }
            if requested_profile is not None:
                args["labels"].update(
                    {
                        PROFILE_LABEL: str(requested_profile.profile_id),
                        USER_LABEL: str(requested_profile.user_id),
                        TENANT_LABEL: str(requested_profile.tenant_id),
                    }
                )
                worker_env.update(
                    {
                        "CLOUD_BROWSER_MANAGED_PROFILE": "1",
                        "CLOUD_BROWSER_PROFILE_DIR": f"/tmp/{PROFILE_DIRNAME}",
                    }
                )
            worker = client.containers.create(
                image_id,
                name=f"{network_name}-worker",
                command=["/bin/sh", "/app/entrypoint.sh"],
                network=network_name,
                mem_limit="2g",
                memswap_limit="2g",
                pids_limit=384,
                nano_cpus=2_000_000_000,
                shm_size="256m",
                tmpfs={
                    "/tmp": "rw,nosuid,nodev,size=512m,mode=1777",
                    "/home/browser": "rw,nosuid,nodev,size=512m,uid=10001,gid=10001,mode=0700",
                },
                environment=worker_env,
                **args,
            )
            worker.start()
            return address(worker, network_name)
    except (DockerException, KeyError, RuntimeError) as exc:
        LOG.warning("Browser session provisioning failed (%s)", type(exc).__name__)
        with suppress(DockerException, RuntimeError):
            stop_instance(session_id)
        fail("cloud_browser_worker_unavailable")


def reconnect_controller(network):
    network.reload()
    me = socket.gethostname()
    if not any(cid.startswith(me) for cid in (network.attrs.get("Containers") or {})):
        network.connect(me, aliases=["agent-platform-controller"])


def worker_address(session_id):
    with closing(docker.from_env(timeout=10)) as client:
        worker = find(client, session_id, "worker")
        if worker is None or worker.status != "running":
            fail("cloud_browser_worker_lost", 409)
        network = get_network(client, session_id)
        if network is None:
            fail("cloud_browser_worker_lost", 409)
        reconnect_controller(network)
        return address(worker, prefix(session_id))


def stale_sessions():
    stale = []
    with closing(docker.from_env(timeout=10)) as client:
        networks = client.networks.list(filters={"label": [f"{LABEL}={NAMESPACE}"]})
        now = datetime.now(UTC)
        for network in networks:
            try:
                sid = UUID(network.attrs["Labels"][SESSION_LABEL])
                timestamp = network.attrs["Created"]
                created = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", timestamp))
                worker = find(client, sid, "worker")
                if (now - created).total_seconds() >= MAX_AGE or (
                    (now - created).total_seconds() >= 90
                    and (worker is None or worker.status != "running")
                ):
                    stale.append(sid)
            except (KeyError, ValueError, RuntimeError, DockerException):
                LOG.warning("Browser session reconciliation failed")
    return stale


async def reap():
    while True:
        try:
            async with LOCK:
                for sid in await asyncio.to_thread(stale_sessions):
                    try:
                        await stop_locked(sid)
                    except (DockerException, RuntimeError):
                        LOG.warning("Browser session cleanup failed")
        except DockerException:
            LOG.warning("Browser node could not reconcile resources")
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app):
    app.state.http = httpx.AsyncClient(
        trust_env=False, timeout=httpx.Timeout(50, connect=2), follow_redirects=False
    )
    task = asyncio.create_task(reap())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await app.state.http.aclose()


# The node must bind only its management interface, never the transient networks
# it attaches to for worker communication.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def check_node_identity(request: Request, call_next):
    expected = request.headers.get(NODE_ID_HEADER, NODE_ID)
    if expected != NODE_ID and authorized(request.headers.get("Authorization")):
        return JSONResponse({"detail": {"code": "cloud_browser_other_node"}}, status_code=409)
    return await call_next(request)


class Epoch(BaseModel):
    epoch: int = Field(ge=1, le=2**31 - 1)


class Origins(Epoch):
    origins: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        min_length=1, max_length=100
    )


class Ensure(Origins):
    profile_id: UUID | None = None
    tenant_id: UUID | None = None
    user_id: UUID | None = None


class ProfileOwner(BaseModel):
    tenant_id: UUID
    user_id: UUID


class Command(Epoch):
    operation: Literal["open", "navigate", "observe", "interact", "screenshot", "tabs"]
    payload: dict
    request_id: str = Field(min_length=1, max_length=200)


class Control(Epoch):
    mode: Literal["agent", "paused", "human"]


@app.get("/health")
async def health():
    return {"status": "ready"}


async def worker_request(session_id, action, data=None, ip=None):
    try:
        ip = ip or await asyncio.to_thread(worker_address, session_id)
        if not ip:
            fail("cloud_browser_worker_unavailable")
        response = await app.state.http.request(
            "GET" if data is None else "POST",
            f"http://{ip}:8765/{action}",
            json=data,
            headers={"Authorization": f"Bearer {ticket(session_id)}"},
        )
        result = response.json()
    except (DockerException, httpx.HTTPError, KeyError, ValueError, RuntimeError):
        fail("cloud_browser_worker_unavailable")
    if not response.is_success:
        detail = result.get("detail", {}) if isinstance(result, dict) else {}
        code = detail.get("code") if isinstance(detail, dict) else None
        fail(code or "cloud_browser_worker_rejected", response.status_code)
    if not isinstance(result, dict):
        fail("cloud_browser_worker_unavailable")
    return result


@app.post("/sessions/{session_id}/ensure")
async def ensure(session_id: UUID, request: Ensure, authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    identity = None
    if request.profile_id is not None:
        if not profile_storage_available():
            fail("cloud_browser_profile_storage_unavailable", 503)
        if request.tenant_id is None or request.user_id is None:
            fail("cloud_browser_profile_scope_required", 400)
        identity = ProfileIdentity(request.tenant_id, request.user_id, request.profile_id)
    if "*" in request.origins and request.origins != ["*"]:
        fail("cloud_browser_invalid_origins", 400)
    async with LOCK:
        ip = await asyncio.to_thread(provision, session_id, request.origins, identity)
        for _ in range(80):
            try:
                result = await worker_request(session_id, "health", ip=ip)
            except HTTPException as exc:
                if exc.detail["code"] != "cloud_browser_worker_unavailable":
                    raise
            else:
                if result.get("epoch") != request.epoch:
                    fail("cloud_browser_stale_epoch", 409)
                if result.get("status") == "ready":
                    return result
                if result.get("status") == "awaiting_profile" and identity is not None:
                    try:
                        await load_profile(session_id, identity, request.epoch, ip)
                        result = await worker_request(
                            session_id, "start-browser", {"epoch": request.epoch}, ip
                        )
                        if result.get("status") == "ready":
                            return result
                    except (DockerException, RuntimeError, HTTPException, httpx.HTTPError) as exc:
                        await asyncio.to_thread(stop_instance, session_id)
                        if isinstance(exc, ProfileStoreError) and not profile_storage_available():
                            fail("cloud_browser_profile_storage_unavailable", 503)
                        fail("cloud_browser_profile_restore_failed")
            await asyncio.sleep(0.5)
    fail("cloud_browser_worker_unavailable")


@app.post("/sessions/{session_id}/health")
async def session_health(session_id: UUID, authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    return await worker_request(session_id, "health")


@app.post("/sessions/{session_id}/command")
async def command(session_id: UUID, request: Command, authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    return await worker_request(session_id, "command", request.model_dump())


@app.post("/sessions/{session_id}/control")
async def control(session_id: UUID, request: Control, authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    return await worker_request(session_id, "control", request.model_dump())


@app.post("/sessions/{session_id}/origins")
async def origins(session_id: UUID, request: Origins, authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    if "*" in request.origins and request.origins != ["*"]:
        fail("cloud_browser_invalid_origins", 400)
    return await worker_request(session_id, "origins", request.model_dump())


def instance_profile(session_id):
    with closing(docker.from_env(timeout=10)) as client:
        return profile_of(find(client, session_id, "worker"))


async def stop_locked(session_id):
    (TERMINAL / str(session_id)).touch(mode=0o600, exist_ok=True)
    identity = await asyncio.to_thread(instance_profile, session_id)
    snapshot = "not_requested"
    if identity is not None:
        snapshot = "not_saved"
        if PROFILE_STORE is not None:
            try:
                health = await worker_request(session_id, "health")
                if health.get("status") in {"ready", "quiesced"}:
                    if health["status"] != "quiesced":
                        result = await worker_request(
                            session_id, "quiesce", {"epoch": health["epoch"]}
                        )
                        if result.get("status") != "quiesced":
                            raise RuntimeError("Browser failed to quiesce")
                    await save_profile(session_id, identity, health["epoch"])
                    snapshot = "saved"
            except (
                DockerException,
                RuntimeError,
                HTTPException,
                httpx.HTTPError,
                ValueError,
                KeyError,
            ) as exc:
                code = exc.detail.get("code") if isinstance(exc, HTTPException) else None
                LOG.warning(
                    "Browser profile was not saved (%s); retaining prior snapshot",
                    code or type(exc).__name__,
                )
    await asyncio.to_thread(stop_instance, session_id)
    return snapshot


@app.post("/sessions/{session_id}/stop")
async def stop(session_id: UUID, authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    try:
        async with LOCK:
            snapshot = await stop_locked(session_id)
    except (DockerException, RuntimeError, OSError):
        LOG.warning("Browser session could not be stopped")
        fail("cloud_browser_cleanup_failed")
    return {"status": "stopped", "profile_snapshot_status": snapshot}


def profile_storage_available() -> bool:
    return PROFILE_STORE is not None and PROFILE_STORE.available()


@app.get("/profiles/capability")
async def profile_capability(authorization: str | None = Header(None)):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    return {"persistence_available": profile_storage_available(), "node_id": NODE_ID}


def delete_profile(identity):
    with closing(docker.from_env(timeout=10)) as client:
        if client.containers.list(
            all=True,
            filters={
                "label": [
                    f"{LABEL}={NAMESPACE}",
                    f"{PROFILE_LABEL}={identity.profile_id}",
                ]
            },
        ):
            fail("cloud_browser_profile_busy", 409)
    PROFILE_STORE.delete(identity)


@app.post("/profiles/{profile_id}/delete")
async def remove_profile(
    profile_id: UUID, owner: ProfileOwner, authorization: str | None = Header(None)
):
    if not authorized(authorization):
        fail("cloud_browser_node_unauthorized", 401)
    if PROFILE_STORE is None:
        fail("cloud_browser_profile_storage_unavailable", 503)
    identity = ProfileIdentity(owner.tenant_id, owner.user_id, profile_id)
    try:
        async with LOCK:
            await asyncio.to_thread(delete_profile, identity)
    except (DockerException, RuntimeError, OSError):
        fail("cloud_browser_profile_delete_failed")
    return {"status": "deleted"}


@app.websocket("/sessions/{session_id}/streams/{role}")
async def stream(
    websocket: WebSocket, session_id: UUID, role: Literal["view", "control"], epoch: int
):
    if not authorized(websocket.headers.get("Authorization")) or not (0 < epoch < 2**31):
        await websocket.close(1008)
        return
    if websocket.headers.get(NODE_ID_HEADER, NODE_ID) != NODE_ID:
        await websocket.close(1008)
        return
    try:
        ip = await asyncio.to_thread(worker_address, session_id)
        async with connect(
            f"ws://{ip}:8765/streams/{role}?epoch={epoch}",
            additional_headers={"Authorization": f"Bearer {ticket(session_id)}"},
            proxy=None,
            logger=WIRE_LOG,
            max_size=MAX_FRAME,
            open_timeout=5,
            close_timeout=2,
        ) as worker:
            await websocket.accept()

            async def upstream():
                while True:
                    await worker.send(await websocket.receive_bytes())

            async def downstream():
                async for frame in worker:
                    if not isinstance(frame, bytes):
                        break
                    await websocket.send_bytes(frame)

            tasks = {asyncio.create_task(upstream()), asyncio.create_task(downstream())}
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (HTTPException, WebSocketDisconnect, DockerException, WebSocketException, OSError):
        pass
    finally:
        with suppress(RuntimeError):
            await websocket.close()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=socket.gethostbyname(
            os.environ.get("CLOUD_BROWSER_NODE_BIND_NAME", "cloud-browser-node")
        ),
        port=8795,
        access_log=False,
        ws_max_size=MAX_FRAME,
        ws_per_message_deflate=False,
        log_level="info",
    )
