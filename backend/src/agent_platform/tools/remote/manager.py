"""RemoteToolManager — lifecycle management for remote HTTP tools."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import structlog
from sqlalchemy import select

from agent_platform.core.credentials import decrypt_fields
from agent_platform.core.execution_scope import execution_user_id
from agent_platform.db.models import RemoteTool, Tenant
from agent_platform.tools.registry import Tool, ToolRegistry

logger = structlog.get_logger()


@dataclass
class RemoteToolConfig:
    """In-memory representation of a remote tool's configuration."""

    id: UUID
    name: str
    label: str
    description: str
    method: str
    url_template: str
    parameters_schema: dict
    headers: dict | None
    auth_type: str
    auth_config: dict | None
    query_params: dict | None
    body_template: dict | None
    response_extract: str | None
    timeout: int
    is_active: bool
    tenant_id: UUID | None = None
    created_by: UUID | None = None
    visibility: str = "tenant"
    tenant_owned: bool = False

    @classmethod
    def from_db(cls, tool: RemoteTool) -> RemoteToolConfig:
        return cls(
            id=tool.id,
            tenant_id=tool.tenant_id,
            created_by=tool.created_by,
            visibility=tool.visibility,
            tenant_owned=tool.tenant_owned,
            name=tool.name,
            label=tool.label,
            description=tool.description,
            method=tool.method,
            url_template=tool.url_template,
            parameters_schema=tool.parameters_schema or {},
            headers=decrypt_fields(tool.headers),
            auth_type=tool.auth_type or "none",
            auth_config=decrypt_fields(tool.auth_config),
            query_params=tool.query_params,
            body_template=tool.body_template,
            response_extract=tool.response_extract,
            timeout=tool.timeout,
            is_active=tool.is_active,
        )


class RemoteToolManager:
    """Manages remote HTTP tools — loads from DB, registers in ToolRegistry, provides lookup."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry
        self._tools: dict[str, RemoteToolConfig] = {}  # name → config

    async def initialize(self, session_factory) -> None:
        """Load all active remote tools from DB and register them."""
        try:
            async with session_factory() as db:
                result = await db.execute(
                    select(RemoteTool).join(Tenant, Tenant.id == RemoteTool.tenant_id)
                    .where(RemoteTool.is_active, Tenant.is_active)
                )
                tools = result.scalars().all()

            for tool in tools:
                try:
                    config = RemoteToolConfig.from_db(tool)
                except ValueError:
                    logger.warning("remote_tool_credentials_unavailable", tool_id=str(tool.id))
                    continue
                await self._register(config)

            logger.info("remote_tools_initialized", count=len(self._tools))
        except Exception as e:
            logger.warning("remote_tools_init_failed", error=str(e))

    async def _register(self, config: RemoteToolConfig) -> None:
        """Register a remote tool into the ToolRegistry and internal map."""
        if not config.is_active:
            return
        existing = self._registry.get(config.name)
        if existing is not None and config.name not in self._tools:
            # Never let a stored remote tool shadow a built-in (or another
            # server's) tool. Rows created before name validation existed are
            # skipped instead of silently replacing the real implementation.
            logger.warning(
                "remote_tool_name_conflict",
                name=config.name,
                existing_description=existing.description[:80],
            )
            return
        tool = Tool(
            name=config.name,
            description=config.description,
            parameters=config.parameters_schema,
            requires_sandbox=False,
            permission_level="read" if config.method in {"GET", "HEAD", "OPTIONS"} else "dangerous",
            timeout=config.timeout,
        )
        self._registry.register(tool)
        self._tools[config.name] = config
        logger.debug("remote_tool_registered", name=config.name)

    async def _unregister(self, name: str) -> None:
        """Remove a remote tool from the ToolRegistry and internal map."""
        if self._tools.pop(name, None) is None:
            return
        # Remove from registry
        if name in self._registry._tools:
            del self._registry._tools[name]
        logger.debug("remote_tool_unregistered", name=name)

    def is_remote_tool(self, name: str) -> bool:
        return name in self._tools

    def is_visible(self, name: str, tenant_id: UUID | None, user_id: UUID | None = None) -> bool:
        """A tenant only sees its own tools; unowned legacy rows stay hidden."""
        config = self._tools.get(name)
        if config is None or not config.is_active or tenant_id is None or config.tenant_id != tenant_id:
            return False
        actor = user_id or execution_user_id(tenant_id)
        return config.visibility == "tenant" or (
            not config.tenant_owned and actor is not None and config.created_by == actor
        )

    def get_config(self, name: str) -> RemoteToolConfig | None:
        return self._tools.get(name)

    def list_for_tenant(self, tenant_id: UUID | None, user_id: UUID | None = None) -> list[tuple[str, RemoteToolConfig]]:
        return [
            (name, config) for name, config in self._tools.items()
            if self.is_visible(name, tenant_id, user_id)
        ]

    def list_all_tools(self) -> list[tuple[str, RemoteToolConfig]]:
        """Return list of (name, config) for all registered remote tools."""
        return list(self._tools.items())

    async def add_tool(self, config: RemoteToolConfig) -> None:
        """Register a new remote tool (called after DB insert)."""
        await self._register(config)

    async def update_tool(self, config: RemoteToolConfig) -> None:
        """Re-register a remote tool after update."""
        await self._unregister(config.name)
        if config.is_active:
            await self._register(config)

    async def remove_tool(self, name: str) -> None:
        """Unregister a remote tool (called before/after DB delete)."""
        await self._unregister(name)

    async def reload_from_db(self, session_factory) -> None:
        """Full reload — clear all and re-register from DB."""
        for name in list(self._tools.keys()):
            await self._unregister(name)
        await self.initialize(session_factory)
