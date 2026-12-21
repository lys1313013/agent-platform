"""MCP Server management routes for personal and tenant-owned resources."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.auth.permissions import (
    can_manage,
    check_creation,
    is_tenant_admin,
    management_condition,
    require_operational,
    visible_filter,
)
from agent_platform.core.credentials import encrypt_secret
from agent_platform.db.connection import get_db
from agent_platform.db.models import MCPServer
from agent_platform.tools.access import validate_connection_url
from agent_platform.tools.mcp.config import server_config as _build_config

logger = structlog.get_logger()

router = APIRouter(prefix="/api/admin/mcp-servers", tags=["admin-mcp"])

# Valid transport types
VALID_TRANSPORTS = {"sse", "streamable-http"}
_HEADER_MASK = "••••••"


def _encrypt_headers(headers: dict[str, str] | None) -> dict[str, str]:
    return {key: encrypt_secret(value) or "" for key, value in (headers or {}).items()}


def _mask_headers(headers: dict | None) -> dict[str, str]:
    return dict.fromkeys(headers or {}, _HEADER_MASK)


def _prefix(server_id: UUID, custom: str | None) -> str:
    # Reserve an immutable namespace even if two users install the same server.
    return f"m{server_id.hex[:12]}_{custom or ''}"



# ---- Schemas ----


class MCPServerOut(BaseModel):
    can_edit: bool
    tenant_owned: bool
    visibility: str
    id: UUID
    name: str
    transport_type: str
    url: str
    headers: dict = {}
    is_active: bool
    tool_prefix: str | None = None
    timeout: int
    status: str
    last_error: str | None = None
    configured_prefix: str | None = None
    tools_count: int = 0
    tools: list[dict] = []

    model_config = {"from_attributes": True}


class MCPServerCreate(BaseModel):
    visibility: Literal["private", "tenant"] = "private"
    tenant_owned: bool = False
    name: str = Field(..., min_length=1, max_length=128)
    transport_type: str = Field(..., pattern=r"^(sse|streamable-http)$")
    url: str = Field(..., min_length=1, max_length=512)
    headers: dict[str, str] = Field(default_factory=dict)
    tool_prefix: str | None = Field(default=None, max_length=18, pattern=r"^[A-Za-z0-9_-]*$")
    timeout: int = Field(default=60, ge=5, le=600)
    is_active: bool = True


class MCPServerUpdate(BaseModel):
    visibility: Literal["private", "tenant"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    transport_type: str | None = Field(default=None, pattern=r"^(sse|streamable-http)$")
    url: str | None = Field(default=None, min_length=1, max_length=512)
    headers: dict[str, str] | None = None
    is_active: bool | None = None
    tool_prefix: str | None = Field(default=None, max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    timeout: int | None = Field(default=None, ge=5, le=600)


# ---- Helpers ----


def _server_to_dict(server: MCPServer, tools_count: int = 0, tools: list[dict] | None = None, *, editable: bool = True) -> dict:
    """Convert MCPServer model to response dict."""
    return {
        "id": server.id,
        "can_edit": editable,
        "tenant_owned": server.tenant_owned,
        "visibility": server.visibility,
        "configured_prefix": (server.tool_prefix or "").removeprefix(_prefix(server.id, "")),
        "name": server.name,
        "transport_type": server.transport_type,
        "url": server.url if editable else "",
        "headers": _mask_headers(server.headers) if editable else {},
        "is_active": server.is_active,
        "tool_prefix": server.tool_prefix,
        "timeout": server.timeout,
        "status": server.status,
        "last_error": "连接失败，请检查服务地址和凭证" if editable and server.last_error else None,
        "tools_count": tools_count,
        "tools": tools or [],
    }


def _get_live_tools(mcp_manager, server: MCPServer) -> tuple[int, list[dict]]:
    """Get live tool info from MCPManager for a server."""
    if not mcp_manager:
        return 0, []
    conn = mcp_manager._connections.get(server.id)
    if conn and conn.connected:
        server.status = "connected"
        tools = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
            }
            for t in mcp_manager.get_server_tools(server.id) or []
        ]
        return len(tools), tools
    if server.is_active:
        server.status = "disconnected"
    return 0, []


async def _try_connect(mcp_manager, server: MCPServer) -> tuple[str, str | None, int, list[dict]]:
    """Try to connect to an MCP server and return (status, error, tools_count, tools)."""
    tools_list = []
    try:
        config = _build_config(server)
        tools = await mcp_manager.add_server(server.id, config)
        tools_list = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
            }
            for t in tools
        ]
        return "connected", None, len(tools), tools_list
    except Exception as e:
        error_msg = f"连接失败（{type(e).__name__}）"
        logger.error(
            "mcp_server_connect_failed_api",
            server_id=str(server.id),
            name=server.name,
            error=error_msg,
        )
        return "error", error_msg, 0, []


# ---- CRUD Endpoints ----


@router.get("", response_model=list[MCPServerOut])
async def list_mcp_servers(
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    """List accessible MCP servers with their current status."""
    result = await db.execute(
        select(MCPServer)
        .where(visible_filter(MCPServer, user.id, user.tenant_id))
        .order_by(MCPServer.created_at)
    )
    servers = result.scalars().all()

    mcp_manager = getattr(request.app.state, "mcp_manager", None)

    admin = await is_tenant_admin(db, user.id, user.tenant_id)
    items = []
    for server in servers:
        tools_count, tools = _get_live_tools(mcp_manager, server)
        items.append(_server_to_dict(
            server, tools_count, tools, editable=can_manage(server, user.id, user.tenant_id, admin),
        ))

    return items


@router.post("", response_model=MCPServerOut)
async def create_mcp_server(
    req: MCPServerCreate,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Create a new MCP Server and attempt to connect."""
    await check_creation(db, user, req.tenant_owned, req.visibility)
    await validate_connection_url(req.url)
    server_id = uuid4()
    server = MCPServer(
        id=server_id, created_by=user.id, tenant_owned=req.tenant_owned, visibility=req.visibility,
        tenant_id=user.tenant_id,
        name=req.name,
        transport_type=req.transport_type,
        url=req.url,
        headers=_encrypt_headers(req.headers),
        is_active=req.is_active,
        tool_prefix=_prefix(server_id, req.tool_prefix),
        timeout=req.timeout,
        status="disconnected",
    )
    db.add(server)
    await db.flush()

    tools_count = 0
    tools_list: list[dict] = []

    # Try to connect if active
    if req.is_active:
        mcp_manager = getattr(request.app.state, "mcp_manager", None)
        if mcp_manager:
            status, error, tools_count, tools_list = await _try_connect(mcp_manager, server)
            server.status = status
            server.last_error = error
            await db.flush()

    return _server_to_dict(server, tools_count=tools_count, tools=tools_list)


@router.get("/{server_id}", response_model=MCPServerOut)
async def get_mcp_server(
    server_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Get a specific MCP Server."""
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, management_condition(MCPServer, user.id, user.tenant_id))
    )
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="MCP Server 不存在")

    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    tools_count, tools = _get_live_tools(mcp_manager, server)

    return _server_to_dict(server, tools_count=tools_count, tools=tools)


@router.put("/{server_id}", response_model=MCPServerOut)
async def update_mcp_server(
    server_id: UUID,
    req: MCPServerUpdate,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Update an MCP Server configuration."""
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, management_condition(MCPServer, user.id, user.tenant_id))
    )
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="MCP Server 不存在")

    require_operational(server)
    if req.visibility is not None:
        await check_creation(db, user, server.tenant_owned, req.visibility)
        server.visibility = req.visibility
    # Apply updates
    if req.name is not None:
        server.name = req.name
    if req.transport_type is not None:
        server.transport_type = req.transport_type
    if req.url is not None:
        await validate_connection_url(req.url)
        server.url = req.url
    if req.headers is not None:
        previous = server.headers or {}
        merged: dict[str, str] = {}
        for key, value in req.headers.items():
            if value == _HEADER_MASK and key in previous:
                merged[key] = previous[key]
            else:
                merged[key] = encrypt_secret(value) or ""
        server.headers = merged
    if req.tool_prefix is not None:
        if server.created_by is not None:
            if len(req.tool_prefix) > 18:
                raise HTTPException(422, "工具前缀最长 18 个字符")
            server.tool_prefix = _prefix(server.id, req.tool_prefix)
        else:
            server.tool_prefix = req.tool_prefix
    if req.timeout is not None:
        server.timeout = req.timeout
    if req.is_active is not None:
        server.is_active = req.is_active

    await db.flush()

    # Reconnect if config changed or activation state changed
    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    tools_count = 0
    tools_list: list[dict] = []

    if mcp_manager:
        # Remove old connection
        await mcp_manager.remove_server(server_id)

        # Reconnect if active
        if server.is_active:
            status, error, tools_count, tools_list = await _try_connect(mcp_manager, server)
            server.status = status
            server.last_error = error
            await db.flush()
        else:
            server.status = "disconnected"
            await db.flush()

    return _server_to_dict(server, tools_count=tools_count, tools=tools_list)


@router.delete("/{server_id}")
async def delete_mcp_server(
    server_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Delete an MCP Server."""
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, management_condition(MCPServer, user.id, user.tenant_id))
    )
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="MCP Server 不存在")

    # Disconnect first
    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    if mcp_manager:
        await mcp_manager.remove_server(server_id)

    await db.delete(server)
    await db.flush()
    return {"message": "MCP Server 已删除"}


@router.post("/{server_id}/refresh", response_model=MCPServerOut)
async def refresh_mcp_server(
    server_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Refresh MCP Server connection and rediscover tools."""
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, management_condition(MCPServer, user.id, user.tenant_id))
    )
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="MCP Server 不存在")

    if not server.is_active:
        raise HTTPException(409, "请先启用 MCP 服务")
    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    if not mcp_manager:
        raise HTTPException(status_code=503, detail="MCP Manager 未初始化")

    if mcp_manager.get_server_tools(server_id) is not None:
        try:
            await mcp_manager.refresh_tools(server_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail="MCP 刷新失败") from exc
        tools_count, tools_list = _get_live_tools(mcp_manager, server)
        status, error = "connected", None
    else:
        status, error, tools_count, tools_list = await _try_connect(mcp_manager, server)
    server.status = status
    server.last_error = error
    await db.flush()

    return _server_to_dict(server, tools_count=tools_count, tools=tools_list)


@router.get("/{server_id}/tools")
async def list_mcp_server_tools(
    server_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    """List tools provided by a specific MCP Server."""
    result = await db.execute(
        select(MCPServer).where(MCPServer.id == server_id, management_condition(MCPServer, user.id, user.tenant_id))
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="MCP Server 不存在")

    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    if not mcp_manager:
        raise HTTPException(status_code=503, detail="MCP Manager 未初始化")

    tools = mcp_manager.get_server_tools(server_id)
    if tools is None:
        raise HTTPException(status_code=404, detail="MCP Server 未连接")

    return [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": t.input_schema,
        }
        for t in tools
    ]
