"""Authenticated client for the opt-in, separately deployed browser node."""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

WIRE_LOG = logging.getLogger("cloud_browser_runtime.wire")
WIRE_LOG.disabled = True
NODE_ID_HEADER = "X-Cloud-Browser-Node-ID"


class CloudBrowserRuntimeError(RuntimeError):
    def __init__(self, code: str, status_code: int = 503) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


@dataclass
class CloudBrowserRuntime:
    enabled: bool
    base_url: str
    token: str = field(repr=False)
    _node_id: UUID | None = field(default=None, init=False, repr=False)

    def _check(self) -> None:
        if not self.enabled:
            raise CloudBrowserRuntimeError("cloud_browser_disabled", 404)
        url = urlsplit(self.base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or len(self.token) < 32
        ):
            raise CloudBrowserRuntimeError("cloud_browser_node_not_configured")

    @staticmethod
    def _session_key(session_id: str) -> str:
        try:
            return str(UUID(session_id))
        except (ValueError, AttributeError, TypeError) as exc:
            raise CloudBrowserRuntimeError("cloud_browser_invalid_session", 400) from exc

    async def node_id(self) -> UUID:
        self._check()
        if self._node_id is None:
            try:
                capabilities = await self._request(
                    "GET", "/profiles/capability", timeout=httpx.Timeout(10, connect=3),
                )
                node_id = UUID(capabilities["node_id"])
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                raise CloudBrowserRuntimeError("cloud_browser_node_identity_unavailable") from error
            if self._node_id is None:
                # Keep this process pinned to the node it identified even if the URL changes targets.
                self._node_id = node_id
        return self._node_id

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}"}
        if self._node_id is not None:
            headers[NODE_ID_HEADER] = str(self._node_id)
        return headers

    async def _request(
        self, method: str, path: str, *, timeout: httpx.Timeout, data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=self._headers(),
                trust_env=False,
                timeout=timeout,
            ) as client:
                response = await client.request(method, path, json=data)
            result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CloudBrowserRuntimeError("cloud_browser_node_unavailable") from exc
        if not isinstance(result, dict):
            raise CloudBrowserRuntimeError("cloud_browser_node_unavailable")
        if not response.is_success:
            detail = result.get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            raise CloudBrowserRuntimeError(
                code if isinstance(code, str) else "cloud_browser_node_rejected",
                response.status_code,
            )
        return result

    async def _post(self, session_id: str, action: str, data: dict[str, Any]) -> dict[str, Any]:
        self._check()
        path = f"/sessions/{self._session_key(session_id)}/{action}"
        await self.node_id()
        return await self._request("POST", path, timeout=httpx.Timeout(65, connect=5), data=data)

    async def ensure(
        self,
        session_id: str,
        epoch: int,
        origins: list[str],
        profile_id: str | None = None,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_origins(origins)
        return await self._post(
            session_id,
            "ensure",
            {
                "epoch": epoch,
                "origins": origins,
                "profile_id": profile_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
            },
        )

    async def command(
        self, session_id: str, epoch: int, operation: str, payload: dict[str, Any], request_id: str
    ) -> dict[str, Any]:
        return await self._post(
            session_id,
            "command",
            {"epoch": epoch, "operation": operation, "payload": payload, "request_id": request_id},
        )

    async def set_control(self, session_id: str, epoch: int, mode: str) -> dict[str, Any]:
        return await self._post(session_id, "control", {"epoch": epoch, "mode": mode})

    @staticmethod
    def _require_origins(origins: list[str]) -> None:
        if not origins or ("*" in origins and origins != ["*"]):
            raise CloudBrowserRuntimeError("cloud_browser_invalid_origins", 400)

    async def set_origins(self, session_id: str, epoch: int, origins: list[str]) -> dict[str, Any]:
        self._require_origins(origins)
        return await self._post(session_id, "origins", {"epoch": epoch, "origins": origins})

    async def health(self, session_id: str) -> dict[str, Any]:
        return await self._post(session_id, "health", {})

    async def stop(self, session_id: str) -> dict[str, Any]:
        return await self._post(session_id, "stop", {})

    @asynccontextmanager
    async def open_stream(
        self, session_id: str, epoch: int, role: str
    ) -> AsyncIterator[ClientConnection]:
        self._check()
        if role not in {"view", "control"} or not isinstance(epoch, int):
            raise CloudBrowserRuntimeError("cloud_browser_invalid_stream", 400)
        url = urlsplit(self.base_url)
        session_key = self._session_key(session_id)
        await self.node_id()
        endpoint = urlunsplit(
            (
                "wss" if url.scheme == "https" else "ws",
                url.netloc,
                f"{url.path.rstrip('/')}/sessions/{session_key}/streams/{role}",
                f"epoch={epoch}",
                "",
            )
        )
        try:
            socket = await connect(
                endpoint,
                additional_headers=self._headers(),
                proxy=None,
                logger=WIRE_LOG,
                max_size=16 * 1024 * 1024,
                open_timeout=5,
                close_timeout=2,
            )
        except InvalidStatus as exc:
            raise CloudBrowserRuntimeError(
                "cloud_browser_stream_rejected", exc.response.status_code
            ) from exc
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise CloudBrowserRuntimeError("cloud_browser_node_unavailable") from exc
        try:
            yield socket
        finally:
            await socket.close()


@lru_cache(maxsize=8)
def _runtime(enabled: bool, base_url: str, token: str) -> CloudBrowserRuntime:
    return CloudBrowserRuntime(enabled=enabled, base_url=base_url, token=token)


def get_runtime() -> CloudBrowserRuntime:
    return _runtime(
        enabled=os.getenv("CLOUD_BROWSER_ENABLED", "").lower() in {"1", "true", "yes", "on"},
        base_url=os.getenv("CLOUD_BROWSER_NODE_URL", "").rstrip("/"),
        token=os.getenv("CLOUD_BROWSER_NODE_TOKEN", ""),
    )
