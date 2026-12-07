"""Authenticated client for the opt-in, separately deployed browser node."""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

WIRE_LOG = logging.getLogger("cloud_browser_runtime.wire")
WIRE_LOG.disabled = True


class CloudBrowserRuntimeError(RuntimeError):
    def __init__(self, code: str, status_code: int = 503) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


@dataclass(frozen=True)
class CloudBrowserRuntime:
    enabled: bool
    base_url: str
    token: str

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

    async def _post(self, session_id: str, action: str, data: dict[str, Any]) -> dict[str, Any]:
        self._check()
        path = f"/sessions/{self._session_key(session_id)}/{action}"
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.token}"},
                trust_env=False,
                timeout=httpx.Timeout(65, connect=5),
            ) as client:
                response = await client.post(path, json=data)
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
        endpoint = urlunsplit(
            (
                "wss" if url.scheme == "https" else "ws",
                url.netloc,
                f"{url.path.rstrip('/')}/sessions/{self._session_key(session_id)}/streams/{role}",
                f"epoch={epoch}",
                "",
            )
        )
        try:
            socket = await connect(
                endpoint,
                additional_headers={"Authorization": f"Bearer {self.token}"},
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


def get_runtime() -> CloudBrowserRuntime:
    return CloudBrowserRuntime(
        enabled=os.getenv("CLOUD_BROWSER_ENABLED", "").lower() in {"1", "true", "yes", "on"},
        base_url=os.getenv("CLOUD_BROWSER_NODE_URL", "").rstrip("/"),
        token=os.getenv("CLOUD_BROWSER_NODE_TOKEN", ""),
    )
