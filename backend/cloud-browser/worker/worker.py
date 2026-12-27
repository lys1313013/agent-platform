"""Private one-session Chromium worker and epoch-fenced RFB bridge."""

import asyncio
import hashlib
import hmac
import json
import os
import sys
import tarfile
import tempfile
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from uuid import uuid4

from browser import Browser, BrowserError, origin
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

Mode = Literal["agent", "paused", "human"]
Role = Literal["view", "control"]
Epoch = Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
Operation = Literal["open", "navigate", "observe", "interact", "tabs", "screenshot"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EpochBody(Strict):
    epoch: Epoch


class Command(EpochBody):
    operation: Operation
    payload: dict
    request_id: str = Field(min_length=1, max_length=128)


class Control(EpochBody):
    mode: Mode


class Origins(EpochBody):
    origins: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(max_length=128)


class Navigate(Strict):
    url: str = Field(min_length=1, max_length=4096)


class Observe(Strict):
    mode: Literal["sync", "wait"] = "sync"


class Interact(Strict):
    action: Literal["click", "fill", "select", "press", "scroll"]
    observation_handle: str = Field(min_length=1, max_length=64)
    ref: str | None = Field(default=None, max_length=16)
    value: str = Field(default="", max_length=4000)
    delta_y: int = Field(default=600, ge=-2000, le=2000)
    purpose: Literal["ordinary", "login", "verification", "payment"] = "ordinary"


class Tabs(Strict):
    tab_id: str | None = Field(default=None, max_length=64)


PAYLOADS = {
    "open": Strict, "navigate": Navigate, "observe": Observe, "interact": Interact,
    "tabs": Tabs, "screenshot": Strict,
}


async def open_rfb(port: int):
    return await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout=2)


class Worker:
    def __init__(self, browser: Browser):
        self.browser = browser
        self.epoch = 1
        self.mode: Mode = "agent"
        self.closed = False
        self.started = False
        self.quiesced = False
        self.profile_restored = False
        self.transitioning = False
        self.uncertain = False
        self.control_plane = asyncio.Lock()
        self.action_lock = asyncio.Lock()
        self.streams: dict[str, tuple[WebSocket, asyncio.Task, asyncio.StreamWriter]] = {}
        self.control_process: asyncio.subprocess.Process | None = None
        self.used_control_stream = False
        self.request_hashes: dict[str, bytes] = {}
        self.replies: OrderedDict[str, tuple[float, dict | BrowserError]] = OrderedDict()

    def require_current(self, epoch: int):
        if self.closed or not self.started:
            raise BrowserError("worker_closed", 503)
        if self.transitioning:
            raise BrowserError("control_transition")
        if epoch != self.epoch:
            raise BrowserError("stale_epoch")

    def permit_stream(self, epoch: int, role: Role) -> bool:
        return (
            not self.closed and self.started and not self.transitioning and self.epoch == epoch
            and ((role == "view" and self.mode == "agent") or (role == "control" and self.mode == "human"))
        )

    async def terminate_streams(self):
        streams, self.streams = self.streams, {}
        for _, task, writer in streams.values():
            # Abort instead of graceful flushing: the previous writer no longer owns input.
            writer.transport.abort()
            task.cancel()
        await asyncio.gather(*(task for _, task, _ in streams.values()), return_exceptions=True)

    async def start_control(self):
        process = await asyncio.create_subprocess_exec(
            "X0tigervnc", "-display", os.environ["DISPLAY"],
            "-localhost", "-rfbport", "5902", "-SecurityTypes", "None",
            "-AcceptSetDesktopSize=0", "-AcceptCutText=0", "-SendCutText=0", "-FrameRate", "25",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        self.control_process = process
        for _ in range(40):
            if process.returncode is not None:
                break
            try:
                _, writer = await open_rfb(5902)
            except (OSError, TimeoutError):
                await asyncio.sleep(0.05)
            else:
                writer.transport.abort()
                return
        await self.stop_control()
        raise BrowserError("control_stream_unavailable", 503)

    async def stop_control(self):
        process, self.control_process = self.control_process, None
        if process is None:
            return
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        # This X11 round trip follows termination of the old input injector.
        barrier = await asyncio.create_subprocess_exec(
            sys.executable, "/app/release_input.py",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            status = await asyncio.wait_for(barrier.wait(), timeout=2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                barrier.kill()
            await barrier.wait()
            raise BrowserError("display_unavailable", 503) from None
        if status != 0:
            raise BrowserError("display_unavailable", 503)

    async def set_control(self, epoch: int, mode: Mode):
        async with self.control_plane:
            if self.closed or not self.started:
                raise BrowserError("worker_closed", 503)
            if epoch == self.epoch and mode == self.mode:
                return {"epoch": self.epoch, "mode": self.mode}
            if epoch != self.epoch + 1:
                raise BrowserError("stale_epoch")
            self.transitioning = True
            try:
                await self.terminate_streams()
                await self.stop_control()
                # The transition marker above rejects even commands already queued for this lock.
                async with self.action_lock:
                    await self.browser.discard()
                    if mode == "agent":
                        await asyncio.wait_for(self.browser.resume_safe(), timeout=8)
                        self.uncertain = False
                    elif mode == "human":
                        await self.start_control()
                    self.epoch, self.mode = epoch, mode
                    self.used_control_stream = False
                    self.request_hashes.clear()
                    self.replies.clear()
                    return {"epoch": self.epoch, "mode": self.mode}
            except BaseException:
                # If transfer failed after revoking an input connection, do not grant it again.
                self.used_control_stream = True
                if self.mode == "agent":
                    self.mode = "paused"
                raise
            finally:
                self.transitioning = False

    async def command(self, body: Command):
        self.require_current(body.epoch)
        if self.mode != "agent":
            raise BrowserError("agent_paused")
        data = PAYLOADS[body.operation].model_validate(body.payload).model_dump()
        async with self.action_lock:
            self.require_current(body.epoch)
            if self.mode != "agent":
                raise BrowserError("agent_paused")
            now = time.monotonic()
            while self.replies and next(iter(self.replies.values()))[0] + 30 <= now:
                self.replies.popitem(last=False)
            fingerprint = hashlib.sha256(
                json.dumps([body.operation, data], sort_keys=True, ensure_ascii=True).encode()
            ).digest()
            if body.request_id in self.request_hashes:
                if not hmac.compare_digest(self.request_hashes[body.request_id], fingerprint):
                    raise BrowserError("request_conflict")
                cached = self.replies.get(body.request_id)
                if not cached:
                    raise BrowserError("duplicate_request")
                if isinstance(cached[1], BrowserError):
                    raise cached[1]
                return cached[1]
            if len(self.request_hashes) >= 4096:
                raise BrowserError("epoch_command_limit", 429)
            writes = body.operation in {"navigate", "interact"} or (
                body.operation == "tabs" and bool(data["tab_id"])
            )
            if writes and self.uncertain:
                raise BrowserError("outcome_unknown")
            self.request_hashes[body.request_id] = fingerprint
            result: dict | BrowserError
            try:
                result = await asyncio.wait_for(self.browser.command(body.operation, data), timeout=15)
            except BrowserError as error:
                result = error
            except asyncio.CancelledError:
                self.uncertain |= writes
                raise
            except Exception:
                self.uncertain |= writes
                result = BrowserError("outcome_unknown", 409) if writes else BrowserError("command_failed", 502)
            if self.closed or self.transitioning or self.epoch != body.epoch:
                if writes and isinstance(result, BrowserError) and result.code == "outcome_unknown":
                    raise result
                raise BrowserError("control_transition")
            self.replies[body.request_id] = (time.monotonic(), result)
            if len(self.replies) > 8:
                self.replies.popitem(last=False)
            if isinstance(result, BrowserError):
                # Avoid storing exception tracebacks with visit-local values or Playwright handles.
                self.replies[body.request_id] = (time.monotonic(), BrowserError(result.code, result.status))
                raise result
            return result

    async def stream(self, websocket: WebSocket, epoch: int, role: Role):
        if not self.permit_stream(epoch, role):
            await websocket.close(1008)
            return
        if (role == "control" and self.used_control_stream) or len(self.streams) >= 8:
            await websocket.close(1008)
            return
        if role == "control":
            self.used_control_stream = True
        writer = None
        stream_id = str(uuid4())
        try:
            reader, writer = await open_rfb(5901 if role == "view" else 5902)
            if not self.permit_stream(epoch, role):
                await websocket.close(1008)
                return
            task = asyncio.current_task()
            assert task is not None
            self.streams[stream_id] = (websocket, task, writer)
            protocol = "binary" if "binary" in websocket.scope.get("subprotocols", []) else None
            await websocket.accept(subprotocol=protocol)

            async def receive():
                while self.permit_stream(epoch, role):
                    data = await websocket.receive_bytes()
                    if not self.permit_stream(epoch, role):
                        return
                    # Viewer is connected to TigerVNC's read-only server, not the input injector.
                    writer.write(data)
                    await writer.drain()

            async def send():
                while self.permit_stream(epoch, role):
                    data = await reader.read(65536)
                    if not data or not self.permit_stream(epoch, role):
                        return
                    await websocket.send_bytes(data)

            tasks = {asyncio.create_task(coro()) for coro in (receive, send)}
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for child in tasks:
                    child.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (ConnectionError, TimeoutError, WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            self.streams.pop(stream_id, None)
            if writer is not None:
                writer.transport.abort()
            try:
                await asyncio.wait_for(websocket.close(1008), timeout=1)
            except (TimeoutError, RuntimeError, WebSocketDisconnect, OSError):
                pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.token = os.environ["CLOUD_BROWSER_WORKER_TOKEN"]
    app.state.browser_stack = AsyncExitStack()
    if os.environ.get("CLOUD_BROWSER_MANAGED_PROFILE") == "1" and not os.environ.get("CLOUD_BROWSER_PROFILE_DIR"):
        raise RuntimeError("A managed profile requires its mounted profile directory")
    browser = Browser(os.environ["CLOUD_BROWSER_PROXY"], json.loads(os.environ.get("CLOUD_BROWSER_ORIGINS", "[]")))
    async with app.state.browser_stack:
        # Refuse readiness unless the browser window has a real RFB backend.
        for attempt in range(20):
            try:
                reader, writer = await open_rfb(5901)
                break
            except OSError:
                if attempt == 19:
                    raise
                await asyncio.sleep(0.1)
        try:
            if not (await asyncio.wait_for(reader.readexactly(12), timeout=2)).startswith(b"RFB "):
                raise RuntimeError("RFB server did not come up")
        finally:
            writer.transport.abort()
        app.state.worker = Worker(browser)
        if os.environ.get("CLOUD_BROWSER_MANAGED_PROFILE") != "1":
            await launch_browser()
        yield
        await app.state.worker.terminate_streams()
        await app.state.worker.stop_control()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


async def launch_browser():
    worker: Worker = app.state.worker
    async with AsyncExitStack() as starting:
        await worker.browser.start(starting)
        app.state.browser_stack.push_async_callback(starting.pop_all().aclose)
    worker.started = True


def authorized(value: str | None):
    return bool(value) and hmac.compare_digest(
        value.encode("utf-8"), f"Bearer {app.state.token}".encode()
    )


def require_token(authorization: str | None = Header(None)):
    if not authorized(authorization):
        raise HTTPException(401, detail={"code": "unauthorized"})


@app.exception_handler(BrowserError)
async def browser_error(_, exc: BrowserError):
    return JSONResponse({"detail": {"code": exc.code}}, status_code=exc.status)


@app.exception_handler(ValidationError)
@app.exception_handler(RequestValidationError)
async def validation_error(_, exc):
    # Default validation responses echo input. Browser commands may contain form data.
    return JSONResponse({"detail": {"code": "invalid_payload"}}, status_code=422)


@app.get("/health", dependencies=[Depends(require_token)])
async def health():
    worker: Worker = app.state.worker
    if worker.quiesced:
        return {"epoch": worker.epoch, "mode": worker.mode, "status": "quiesced"}
    if worker.closed or (worker.started and not worker.browser.connected):
        raise BrowserError("worker_closed", 503)
    return {"epoch": worker.epoch, "mode": worker.mode, "status": "ready" if worker.started else "awaiting_profile"}


@app.post("/command", dependencies=[Depends(require_token)])
async def command(body: Command):
    return await app.state.worker.command(body)


@app.post("/control", dependencies=[Depends(require_token)])
async def control(body: Control):
    try:
        return await app.state.worker.set_control(body.epoch, body.mode)
    except BrowserError:
        raise
    except Exception:
        raise BrowserError("control_transition_failed", 503) from None


@app.post("/origins", dependencies=[Depends(require_token)])
async def origins(body: Origins):
    worker: Worker = app.state.worker
    async with worker.action_lock:
        worker.require_current(body.epoch)
        requested = {"*"} if body.origins == ["*"] else {origin(item) for item in body.origins}
        if ("*" in requested and worker.browser.origins != requested) or not worker.browser.origins <= requested:
            raise BrowserError("origins_conflict")
        worker.browser.origins = requested
        await worker.browser.discard()
    return {"epoch": body.epoch, "origins": sorted(requested)}


PROFILE_DIR = Path("/tmp/chromium-profile")
PROFILE_MAX_BYTES = 64 * 1024 * 1024


def unpack_profile(stream):
    try:
        with tarfile.open(fileobj=stream, mode="r:") as archive, tempfile.TemporaryDirectory(
            prefix="agent-platform-profile-import-", dir="/tmp"
        ) as staging:
            root = Path(staging)
            seen = set()
            total_bytes = 0
            for item in archive:
                parts = PurePosixPath(item.name).parts
                if (
                    not parts or parts[0] != PROFILE_DIR.name or ".." in parts
                    or len(parts) > 32 or len(item.name) > 1024 or len(seen) >= 10000
                    or parts in seen or not (item.isfile() or item.isdir()) or item.issparse()
                    or (len(parts) == 1 and not item.isdir())
                ):
                    raise BrowserError("invalid_profile_archive", 422)
                total_bytes += item.size
                if item.size < 0 or total_bytes > PROFILE_MAX_BYTES:
                    raise BrowserError("profile_too_large", 413)
                seen.add(parts)
                member = item.replace(
                    name="/".join(parts), mode=0o700 if item.isdir() else 0o600,
                    uid=None, gid=None, uname=None, gname=None, deep=False,
                )
                archive.extract(member, root, filter="data")
            imported = root / PROFILE_DIR.name
            if not imported.is_dir() or PROFILE_DIR.exists() or PROFILE_DIR.is_symlink():
                raise BrowserError("invalid_profile_archive", 422)
            imported.rename(PROFILE_DIR)
    except (OSError, ValueError, tarfile.TarError):
        raise BrowserError("invalid_profile_archive", 422) from None


@app.post("/restore-profile", dependencies=[Depends(require_token)])
async def restore_profile(request: Request, epoch: int):
    worker: Worker = app.state.worker
    async with worker.control_plane:
        if (
            worker.closed or worker.started or worker.profile_restored or epoch != worker.epoch
            or os.getenv("CLOUD_BROWSER_MANAGED_PROFILE") != "1"
            or os.getenv("CLOUD_BROWSER_PROFILE_DIR") != str(PROFILE_DIR)
        ):
            raise BrowserError("profile_restore_unavailable")
        with tempfile.TemporaryFile(dir="/tmp") as stream:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > PROFILE_MAX_BYTES:
                    raise BrowserError("profile_too_large", 413)
                stream.write(chunk)
            stream.seek(0)
            await asyncio.to_thread(unpack_profile, stream)
        worker.profile_restored = True
    return {"epoch": epoch, "status": "profile_restored"}


def pack_profile(stream):
    class BoundedWriter:
        def write(self, data):
            if stream.tell() + len(data) > PROFILE_MAX_BYTES:
                raise BrowserError("profile_too_large", 413)
            return stream.write(data)

    count = 0
    with tarfile.open(fileobj=BoundedWriter(), mode="w|") as archive:
        for parent, _, files in os.walk(PROFILE_DIR, followlinks=False):
            entries = [Path(parent), *(Path(parent) / name for name in files)]
            for path in entries:
                if path.is_symlink():
                    continue
                relative = path.relative_to(PROFILE_DIR.parent)
                info = archive.gettarinfo(str(path), str(relative))
                if not info or not (info.isfile() or info.isdir()):
                    continue
                count += 1
                if count > 10000:
                    raise BrowserError("profile_too_large", 413)
                info = info.replace(
                    mode=0o700 if info.isdir() else 0o600,
                    uid=10001, gid=10001, uname="browser", gname="browser", deep=False,
                )
                if info.isfile():
                    if info.size > PROFILE_MAX_BYTES:
                        raise BrowserError("profile_too_large", 413)
                    with path.open("rb") as source:
                        archive.addfile(info, source)
                else:
                    archive.addfile(info)
    if count == 0:
        raise BrowserError("profile_export_unavailable")


@app.get("/export-profile", dependencies=[Depends(require_token)])
async def export_profile(epoch: int):
    worker: Worker = app.state.worker
    async with worker.control_plane:
        if (
            not worker.quiesced or not worker.started or epoch != worker.epoch
            or os.getenv("CLOUD_BROWSER_MANAGED_PROFILE") != "1"
            or os.getenv("CLOUD_BROWSER_PROFILE_DIR") != str(PROFILE_DIR)
        ):
            raise BrowserError("profile_export_unavailable")
        stream = tempfile.TemporaryFile(dir="/tmp")
        try:
            await asyncio.to_thread(pack_profile, stream)
            size = stream.tell()
            stream.seek(0)
        except BaseException:
            stream.close()
            raise

    def contents():
        try:
            while chunk := stream.read(65536):
                yield chunk
        finally:
            stream.close()

    return StreamingResponse(
        contents(), media_type="application/x-tar",
        headers={"Content-Length": str(size), "Cache-Control": "no-store"},
    )


@app.post("/start-browser", dependencies=[Depends(require_token)])
async def start_browser(body: EpochBody):
    worker: Worker = app.state.worker
    async with worker.control_plane:
        if worker.closed or body.epoch != worker.epoch:
            raise BrowserError("stale_epoch")
        if not worker.started:
            try:
                await launch_browser()
            except Exception:
                raise BrowserError("browser_start_failed", 503) from None
    return {"epoch": body.epoch, "status": "ready"}


@app.post("/quiesce", dependencies=[Depends(require_token)])
async def quiesce(body: EpochBody):
    worker: Worker = app.state.worker
    async with worker.control_plane:
        if body.epoch != worker.epoch:
            raise BrowserError("stale_epoch")
        if worker.quiesced:
            return {"epoch": body.epoch, "status": "quiesced"}
        if worker.closed:
            raise BrowserError("quiesce_incomplete", 503)
        worker.closed = True
        await worker.terminate_streams()
        await worker.stop_control()
        async with worker.action_lock:
            try:
                await app.state.browser_stack.aclose()
            except Exception:
                raise BrowserError("quiesce_incomplete", 503) from None
        worker.quiesced = True
    return {"epoch": body.epoch, "status": "quiesced"}


@app.websocket("/streams/{role}")
async def streams(websocket: WebSocket, role: Role, epoch: int):
    if not authorized(websocket.headers.get("authorization")):
        await websocket.close(1008)
        return
    await app.state.worker.stream(websocket, epoch, role)
