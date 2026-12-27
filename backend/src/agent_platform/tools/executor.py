"""Tool execution engine — security checks + sandbox dispatch."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import posixpath
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import structlog

from agent_platform.browser.context import BrowserHandoff, is_private_browser_tool
from agent_platform.core.config import settings
from agent_platform.db.sanitize import sanitize_pg_text
from agent_platform.hooks import get_hook_manager
from agent_platform.observation.recorder import bind_tool_span, get_recorder
from agent_platform.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from agent_platform.core.agent import DelegationContext
    from agent_platform.sandbox import ExecResult, SandboxManager
    from agent_platform.tools.mcp.manager import MCPManager
    from agent_platform.tools.remote.executor import RemoteToolExecutor
    from agent_platform.tools.remote.manager import RemoteToolConfig, RemoteToolManager

logger = structlog.get_logger(__name__)


class SecurityError(Exception):
    """Raised when a tool call violates security policy."""


def visible_registry_tools(tool_executor, tenant_id: UUID | None, user_id: UUID | None = None, *, include_remote: bool = True) -> list:
    """Registry tools minus remote tools owned by another tenant.

    Only a real RemoteToolManager participates: tests and callers may pass a
    mock executor whose registry is the only meaningful attribute.
    """
    from agent_platform.tools.remote.manager import RemoteToolManager

    tools = tool_executor.registry.list_tools()
    manager = getattr(tool_executor, "remote_manager", None)
    if not isinstance(manager, RemoteToolManager):
        return tools
    return [
        tool for tool in tools
        if not manager.is_remote_tool(tool.name) or (include_remote and manager.is_visible(tool.name, tenant_id, user_id))
    ]


@dataclass
class ToolResult:
    """Result from tool execution."""

    tool_call_id: str
    name: str
    arguments: dict
    output: str
    success: bool
    error: str | None = None
    duration_ms: float = 0
    file_changes: list[dict] = field(default_factory=list)
    output_chars: int = 0
    output_bytes: int = 0
    output_file: str | None = None
    # Ephemeral pixels: consumed by AgentLoop, never part of output/trace/SSE text.
    image_data: str | None = field(default=None, repr=False)


@dataclass
class SandboxToolOutput:
    """Sandbox output plus files changed while the tool was running."""

    text: str
    file_changes: list[dict] = field(default_factory=list)
    image_data: str | None = field(default=None, repr=False)
    success: bool = True
    error: str | None = None


class ToolExecutor:
    """
    Unified tool execution engine.

    Responsibilities:
    - Path safety validation (no /workspace traversal)
    - Dangerous command blacklist
    - Output preview (>50K chars) with full results saved to workspace files
    - Sandbox dispatch for requires_sandbox tools
    """

    MAX_OUTPUT_SIZE = 50_000
    _CAPTURE_NOTICE = "[Sandbox capture limit reached. For larger results, direct output to a workspace file.]"
    # Ceiling for direct-handler tools that have no registry metadata.
    DEFAULT_DIRECT_TOOL_TIMEOUT = 300.0

    # Known-destructive shell patterns. A convenience guard, never a security
    # boundary: the sandbox is, and commands can be rewritten to evade this list.
    DANGEROUS_COMMANDS = (
        "rm -rf /",
        "mkfs",
        "dd if=/dev/zero",
        ":(){:|:&};:",
        ":(){ :|:& };:",
        "chmod -r 777 /",
        "> /dev/sda",
        "wget|sh",
        "curl|sh",
        "nc -l",
        "ncat -l",
    )

    def __init__(
        self,
        registry: ToolRegistry,
        sandbox_mgr: SandboxManager,
        direct_handlers: dict[str, Callable] | None = None,
        mcp_manager: MCPManager | None = None,
        remote_manager: RemoteToolManager | None = None,
        remote_executor: RemoteToolExecutor | None = None,
    ) -> None:
        self.registry = registry
        self.sandbox_mgr = sandbox_mgr
        self.direct_handlers: dict[str, Callable] = direct_handlers or {}
        self.direct_handler_permissions: dict[str, str] = {}
        self.mcp_manager: MCPManager | None = mcp_manager
        self.remote_manager: RemoteToolManager | None = remote_manager
        self.remote_executor: RemoteToolExecutor | None = remote_executor
        # Cache for file analysis results: key = "workspace_id:path" -> FileMeta dict
        self._file_meta_cache: dict[str, dict] = {}
        # Bounded evidence for explicitly requested skill sample validation.
        self.skill_execution_evidence: dict[tuple[str, str, str], dict] = {}

    def register_direct_handler(self, name: str, handler: Callable, *, permission_level: str = "dangerous") -> None:
        """Register a handler for a non-sandbox tool."""
        if permission_level not in {"read", "write", "dangerous"}:
            raise ValueError("Unknown tool permission level")
        self.direct_handlers[name] = handler
        self.direct_handler_permissions[name] = permission_level

    async def execute(
        self,
        tool_name: str,
        arguments: dict,
        tool_call_id: str,
        user_id: str,
        session_id: str,
        delegation: DelegationContext | None = None,
        event_queue: asyncio.Queue | None = None,
        workspace_id: str | None = None,
        workspace_slug: str | None = None,
        allowed_tools: set[str] | None = None,
        trust_level: str = "ask_dangerous",
        approved: bool = False,
        outer_timeout: asyncio.Timeout | None = None,
    ) -> ToolResult:
        """Execute a tool with security checks and sandbox dispatch.

        Args:
            workspace_id: Workspace ID for file operations
            workspace_slug: Workspace slug (directory name in sandbox)
            allowed_tools: If set, only tools in this set can be executed.
                None means all tools are allowed (default for parent agents).
        """
        t_start = time.monotonic()
        from agent_platform.tools.policy import requires_approval

        # A denied direct dispatch must not fire side-effecting pre-tool hooks.
        if (allowed_tools is not None and tool_name not in allowed_tools) or (
            requires_approval(self, tool_name, trust_level) and not approved
        ):
            return await self._execute_impl(
                tool_name, arguments, tool_call_id, user_id, session_id,
                allowed_tools=allowed_tools, trust_level=trust_level, approved=approved,
                t_start=t_start,
            )
        get_hook_manager().fire_nowait(
            "PreToolUse",
            user_id=user_id,
            session_id=session_id,
            workspace_id=workspace_id,
            workspace_slug=workspace_slug,
            data={
                "tool_name": tool_name,
                "exec_type": self._exec_type(tool_name),
                "arguments": arguments,
                "is_delegation": delegation is not None,
            },
        )
        timeout_s = self.tool_timeout(tool_name)
        with bind_tool_span() as span_id:
            try:
                async with asyncio.timeout(timeout_s):
                    result = await self._execute_impl(
                        tool_name=tool_name,
                        arguments=arguments,
                        tool_call_id=tool_call_id,
                        user_id=user_id,
                        session_id=session_id,
                        delegation=delegation,
                        event_queue=event_queue,
                        workspace_id=workspace_id,
                        workspace_slug=workspace_slug,
                        allowed_tools=allowed_tools,
                        t_start=t_start,
                        trust_level=trust_level,
                        approved=approved,
                    )
            except TimeoutError:
                result = ToolResult(
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    arguments=arguments,
                    output="",
                    success=False,
                    error=f"Tool '{tool_name}' timed out after {timeout_s:g}s",
                    duration_ms=(time.monotonic() - t_start) * 1000,
                )
            except asyncio.CancelledError:
                if span_id is not None:
                    get_recorder().record_tool_call(
                        span_id=span_id,
                        tool_name=tool_name,
                        exec_type=self._exec_type(tool_name),
                        duration_ms=(time.monotonic() - t_start) * 1000,
                        is_error=True,
                        error_type="timeout" if outer_timeout is not None and outer_timeout.expired() else "interrupted",
                    )
                raise
        if tool_name in {"run_shell", "run_code"}:
            self.skill_execution_evidence[(user_id, session_id, tool_call_id)] = {
                "tool": tool_name, "arguments": arguments,
                "success": result.success,
                "output": (result.output if result.success else result.error or "")[:16000],
            }
            while len(self.skill_execution_evidence) > 100:
                self.skill_execution_evidence.pop(next(iter(self.skill_execution_evidence)))
        if result.success and tool_name in {"write_file", "edit_file", "run_shell", "run_code"}:
            self._invalidate_file_meta(str(workspace_id or user_id))
        if result.success and not is_private_browser_tool(tool_name):
            await self._prepare_output(result, user_id, session_id, workspace_id, workspace_slug)
        result.duration_ms = (time.monotonic() - t_start) * 1000
        self._record_tool_call(result, user_id, session_id, span_id=span_id)
        get_hook_manager().fire_nowait(
            "PostToolUse",
            user_id=user_id,
            session_id=session_id,
            workspace_id=workspace_id,
            workspace_slug=workspace_slug,
            data={
                "tool_name": result.name,
                "exec_type": self._exec_type(result.name),
                "success": result.success,
                "error_type": self._error_type(result),
                "duration_ms": int(result.duration_ms),
                "output_excerpt": (result.output if result.success else result.error or "")[:500],
                "is_truncated": result.output_file is not None,
                "output_file": result.output_file,
            },
        )
        return result

    async def _execute_impl(
        self,
        tool_name: str,
        arguments: dict,
        tool_call_id: str,
        user_id: str,
        session_id: str,
        delegation: DelegationContext | None = None,
        event_queue: asyncio.Queue | None = None,
        workspace_id: str | None = None,
        workspace_slug: str | None = None,
        allowed_tools: set[str] | None = None,
        t_start: float = 0.0,
        trust_level: str = "ask_dangerous",
        approved: bool = False,
    ) -> ToolResult:
        """Original dispatch body (wrapped by ``execute`` for observation)."""
        from agent_platform.tools.builtin import BUILTIN_TOOL_NAMES
        from agent_platform.tools.policy import requires_approval

        # Built-in names always resolve to the built-in implementation, even
        # if a stored MCP/remote definition claims the same name.
        reserved = tool_name in BUILTIN_TOOL_NAMES

        # ---- Tool permission check (runtime safety net) ----
        if allowed_tools is not None and tool_name not in allowed_tools:
            return ToolResult(
                tool_call_id=tool_call_id,
                name=tool_name,
                arguments=arguments,
                output="",
                success=False,
                error=f"Permission denied: tool '{tool_name}' is not available to this agent.",
                duration_ms=(time.monotonic() - t_start) * 1000,
            )

        if requires_approval(self, tool_name, trust_level) and not approved:
            return ToolResult(tool_call_id, tool_name, arguments, "", False,
                              error="Approval required: this tool was not authorized by the user")

        # ---- MCP tool routing ----
        if not reserved and self.mcp_manager and self.mcp_manager.is_mcp_tool(tool_name):
            try:
                server_id = await self._authorize_mcp_tool(tool_name, user_id)
                output = await self.mcp_manager.call_tool(tool_name, arguments, server_id=server_id)
                return ToolResult(
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    arguments=arguments,
                    output=output,
                    success=True,
                    duration_ms=(time.monotonic() - t_start) * 1000,
                )
            except Exception as e:
                return ToolResult(
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    arguments=arguments,
                    output="",
                    success=False,
                    error=f"MCP error: {e}",
                    duration_ms=(time.monotonic() - t_start) * 1000,
                )

        # ---- Remote tool routing ----
        if not reserved and self.remote_manager and self.remote_manager.is_remote_tool(tool_name):
            try:
                config = await self._authorize_remote_tool(tool_name, user_id)
                output = await self.remote_executor.call_config(config, arguments)
                return ToolResult(
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    arguments=arguments,
                    output=output,
                    success=True,
                    duration_ms=(time.monotonic() - t_start) * 1000,
                )
            except Exception as e:
                return ToolResult(
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    arguments=arguments,
                    output="",
                    success=False,
                    error=f"Remote tool error: {e}",
                    duration_ms=(time.monotonic() - t_start) * 1000,
                )

        # ---- Built-in tool routing ----
        tool = self.registry.get(tool_name)

        if not tool:
            # 允许仅注册 direct handler 而无 registry ToolDef 的工具（如 pet_action）
            if tool_name in self.direct_handlers:
                try:
                    output = await self._execute_direct(
                        tool_name, arguments, user_id, session_id, delegation, event_queue,
                        tool_call_id=tool_call_id,
                        workspace_id=workspace_id,
                        workspace_slug=workspace_slug,
                        allowed_tools=allowed_tools,
                    )
                    return ToolResult(
                        tool_call_id=tool_call_id,
                        name=tool_name,
                        arguments=arguments,
                        output=output,
                        success=getattr(output, "success", True),
                        error=getattr(output, "error", None),
                        duration_ms=(time.monotonic() - t_start) * 1000,
                    )
                except Exception as e:
                    return ToolResult(
                        tool_call_id=tool_call_id,
                        name=tool_name,
                        arguments=arguments,
                        output="",
                        success=False,
                        error=str(e),
                        duration_ms=(time.monotonic() - t_start) * 1000,
                    )
            return ToolResult(
                tool_call_id=tool_call_id,
                name=tool_name,
                arguments=arguments,
                output="",
                success=False,
                error=f"Unknown tool: {tool_name}",
                duration_ms=(time.monotonic() - t_start) * 1000,
            )

        try:
            # 1. Security checks
            image_data = None
            if tool_name == "run_shell":
                self._check_dangerous_command(arguments.get("command", ""))

            # 2. Path safety
            if "path" in arguments:
                self._validate_path(arguments["path"])

            # 3. Execute
            if tool.requires_sandbox:
                sandbox_output = await self._execute_in_sandbox(
                    tool_name, arguments, user_id, session_id, workspace_id, workspace_slug
                )
                success = getattr(sandbox_output, "success", True)
                error = getattr(sandbox_output, "error", None)
                if isinstance(sandbox_output, SandboxToolOutput):
                    output = sandbox_output.text
                    file_changes = sandbox_output.file_changes
                    image_data = sandbox_output.image_data
                else:
                    output = sandbox_output
                    file_changes = []
            else:
                output = await self._execute_direct(
                    tool_name, arguments, user_id, session_id, delegation, event_queue,
                    tool_call_id=tool_call_id,
                    workspace_id=workspace_id,
                    workspace_slug=workspace_slug,
                    allowed_tools=allowed_tools,
                )
                success = getattr(output, "success", True)
                error = getattr(output, "error", None)
                file_changes = []
                if isinstance(output, SandboxToolOutput):
                    image_data = output.image_data
                    output = output.text

            return ToolResult(
                tool_call_id=tool_call_id,
                name=tool_name,
                arguments=arguments,
                output=output,
                success=success,
                error=error,
                file_changes=file_changes,
                image_data=image_data,
                duration_ms=(time.monotonic() - t_start) * 1000,
            )

        except BrowserHandoff:
            raise
        except SecurityError as e:
            return ToolResult(
                tool_call_id=tool_call_id,
                name=tool_name,
                arguments=arguments,
                output="",
                success=False,
                error=f"Security error: {e}",
                duration_ms=(time.monotonic() - t_start) * 1000,
            )
        except Exception as e:
            return ToolResult(
                tool_call_id=tool_call_id,
                name=tool_name,
                arguments=arguments,
                output="",
                success=False,
                error=str(e),
                duration_ms=(time.monotonic() - t_start) * 1000,
            )

    async def _authorize_mcp_tool(self, tool_name: str, user_id: str) -> UUID:
        """Recheck live tenant membership and service ownership at dispatch."""
        from uuid import UUID

        from sqlalchemy import select

        from agent_platform.auth.permissions import visible_filter
        from agent_platform.core.execution_scope import (
            execution_tenant_id,
            require_execution_user,
        )
        from agent_platform.db.connection import get_session_factory
        from agent_platform.db.models import MCPServer
        from agent_platform.tools.mcp.config import server_config

        uid = UUID(user_id)
        tenant = execution_tenant_id(uid)
        if tenant is None:
            raise SecurityError("MCP execution requires an authorized tenant context")
        server_id = self.mcp_manager.server_for_tool(tool_name, tenant)
        async with get_session_factory()() as db:
            await require_execution_user(db, uid, tenant)
            server = await db.scalar(select(MCPServer).where(
                MCPServer.id == server_id, visible_filter(MCPServer, uid, tenant), MCPServer.is_active,
            ))
            if server is None:
                raise SecurityError("MCP service is not available in the execution tenant")
            if not self.mcp_manager.matches_config(server.id, server_config(server)):
                raise SecurityError("MCP 服务配置已变更，请等待重新连接")
            return server.id

    async def _authorize_remote_tool(self, tool_name: str, user_id: str) -> RemoteToolConfig:
        """A remote tool may only run in the tenant that owns its configuration."""
        from uuid import UUID

        from sqlalchemy import select

        from agent_platform.auth.permissions import visible_filter
        from agent_platform.core.execution_scope import (
            execution_tenant_id,
            require_execution_user,
        )
        from agent_platform.db.connection import get_session_factory
        from agent_platform.db.models import RemoteTool
        from agent_platform.tools.remote.manager import RemoteToolConfig

        uid = UUID(user_id)
        tenant = execution_tenant_id(uid)
        if tenant is None:
            raise SecurityError("Remote tool execution requires an authorized tenant context")
        config = self.remote_manager.get_config(tool_name) if self.remote_manager else None
        if config is None or not config.is_active or config.tenant_id != tenant:
            raise SecurityError("Remote tool is not available in the execution tenant")
        async with get_session_factory()() as db:
            await require_execution_user(db, uid, tenant)
            row = await db.scalar(select(RemoteTool).where(
                RemoteTool.id == config.id, RemoteTool.name == tool_name,
                visible_filter(RemoteTool, uid, tenant), RemoteTool.is_active,
            ))
            if row is None or row.method != config.method:
                raise SecurityError("Remote tool is disabled or has changed")
            return RemoteToolConfig.from_db(row)

    def visible_tools(self, tenant_id: UUID | None) -> list:
        return visible_registry_tools(self, tenant_id)

    def tool_timeout(self, tool_name: str) -> float:
        """Outer dispatch ceiling. The tool's own timeout normally fires first."""
        if self.mcp_manager and self.mcp_manager.is_mcp_tool(tool_name):
            resolver = getattr(self.mcp_manager, "timeout_for", None)
            if callable(resolver):
                try:
                    return float(resolver(tool_name))
                except (TypeError, ValueError):
                    pass
            return 60.0
        tool = self.registry.get(tool_name)
        if tool_name in {"run_shell", "run_code"}:
            # The sandbox enforces command_timeout; that ceiling must win.
            return float(max(tool.timeout if tool else 0, settings.sandbox.command_timeout)) + 5
        if tool is None:
            return self.DEFAULT_DIRECT_TOOL_TIMEOUT
        if self.remote_manager and self.remote_manager.is_remote_tool(tool_name):
            # The HTTP client reports its own timeout; leave it a beat to do so.
            return float(tool.timeout) + 5
        return float(tool.timeout)

    # ---- Observation recording ----

    def _exec_type(self, tool_name: str) -> str:
        if self.mcp_manager and self.mcp_manager.is_mcp_tool(tool_name):
            return "mcp"
        if self.remote_manager and self.remote_manager.is_remote_tool(tool_name):
            return "remote"
        tool = self.registry.get(tool_name)
        if tool and tool.requires_sandbox:
            return "sandbox"
        return "direct"

    @staticmethod
    def _error_type(result: ToolResult) -> str | None:
        if result.name == "delegate_task" and (result.error or result.output).startswith("Error: delegation timed out"):
            return "timeout"
        if result.success or not result.error:
            return None
        err = result.error
        if err.startswith(f"Tool '{result.name}' timed out"):
            return "timeout"
        if "Security error" in err:
            return "security"
        if "Permission denied" in err:
            return "permission"
        if err.startswith("MCP error"):
            return "mcp"
        if err.startswith("Remote tool error"):
            return "remote"
        if err.startswith("Unknown tool"):
            return "unknown"
        return "tool_error"

    def _record_tool_call(
        self, result: ToolResult, user_id: str, session_id: str, *, span_id: UUID | None = None,
    ) -> None:
        try:
            output = result.output if result.success else (result.error or "")
            output_chars = result.output_chars if result.success else len(output)
            output_bytes = result.output_bytes if result.success else len(output.encode("utf-8", errors="replace"))
            args_json = json.dumps(result.arguments, ensure_ascii=False, default=str)
            arg_chars = len(args_json)
            arg_bytes = len(args_json.encode("utf-8", errors="replace"))
            error_type = self._error_type(result)
            get_recorder().record_tool_call(
                tool_name=result.name,
                exec_type=self._exec_type(result.name),
                duration_ms=result.duration_ms,
                is_error=not result.success or error_type == "timeout",
                error_type=error_type,
                user_id=user_id,
                session_id=session_id,
                arg_bytes=arg_bytes,
                arg_chars=arg_chars,
                output_bytes=output_bytes,
                output_chars=output_chars,
                est_injected_tokens=int(len(output) / 4) if output else None,
                is_truncated=result.output_file is not None,
                span_id=span_id,
            )
        except Exception:
            logger.exception("tool_observation_record_failed", tool_name=result.name)

    # ---- Security Checks ----

    def _check_dangerous_command(self, command: str) -> None:
        """Block known-dangerous shell commands."""
        cmd_lower = command.lower().replace(" ", "")
        for pattern in self.DANGEROUS_COMMANDS:
            if pattern.replace(" ", "") in cmd_lower:
                raise SecurityError(f"Dangerous command blocked: {pattern}")

    def _validate_path(self, path: str) -> None:
        """Prevent path traversal outside /workspace."""
        # Normalize the path manually (PurePosixPath doesn't have resolve())
        import posixpath

        normalized = posixpath.normpath(posixpath.join("/workspace", path))
        if not normalized.startswith("/workspace"):
            raise SecurityError(f"Path traversal blocked: {path}")

    async def _prepare_output(
        self, result: ToolResult, user_id: str, session_id: str,
        workspace_id: str | None, workspace_slug: str | None,
    ) -> None:
        """Persist before shortening; failed persistence must never discard output."""
        raw = result.output
        output = sanitize_pg_text(raw)
        result.output = output
        result.output_chars = len(raw)
        data = raw.encode("utf-8")
        result.output_bytes = len(data)
        if len(output) <= self.MAX_OUTPUT_SIZE:
            return
        clipped = output.startswith(self._CAPTURE_NOTICE)
        result_label = "Captured tool output" if clipped else "Full tool output"

        ws_id, ws_slug = workspace_id or user_id, workspace_slug or "default"
        relative_path = f"tool-results/{uuid4().hex}.txt"
        path = f"/workspace/{ws_slug}/{relative_path}"
        try:
            sandbox = await self.sandbox_mgr.get_or_create(user_id, session_id, ws_id, ws_slug)
            durable = await self.sandbox_mgr.write_workspace_file(
                sandbox, ws_id, ws_slug, relative_path, data,
            )
        except Exception:
            logger.exception("tool_output_persist_failed", tool_name=result.name, session_id=session_id)
            # The tool may have performed a mutation. Do not turn a storage failure
            # into a tool failure that invites a duplicate execution.
            result.output = (
                f"[{result_label} could not be saved to a file. Returning captured text. "
                "Do not rerun the tool just to recover its output.]\n" + output
            )
            return

        result.output_file = path
        result.file_changes.append({
            "action": "created", "workspace_id": str(ws_id), "path": relative_path,
            "filename": posixpath.basename(relative_path), "mime_type": "text/plain",
            "size": len(data),
        })
        header = (
            f"[{result_label} saved: {path}]\n"
            f"Total: {len(raw)} characters. The following is a preview, not the complete result.\n"
            f'Read with read_file({{"path": "{path}", "offset_chars": 0, "limit_chars": 20000}}); '
            "advance offset_chars to continue, or use file_grep to search.\n"
        )
        if not durable:
            header += "File is available in this sandbox only; durable storage is unavailable.\n"
        footer = "\n[Preview ends; read the saved file for the rest.]"
        budget = self.MAX_OUTPUT_SIZE - len(header) - len(footer)
        cut = output.rfind("\n", 0, budget)
        if cut < budget // 2:
            cut = budget
        result.output = header + output[:cut] + footer

    # ---- Execution Dispatch ----

    # Max file size (bytes) for unrestricted read_file (no offset/limit)
    SAFE_READ_LIMIT = 1_000_000  # 1 MB
    FILE_META_CACHE_MAX = 256

    def _cache_file_meta(self, cache_key: str, meta: dict) -> None:
        if len(self._file_meta_cache) >= self.FILE_META_CACHE_MAX:
            self._file_meta_cache.pop(next(iter(self._file_meta_cache)))
        self._file_meta_cache[cache_key] = meta

    def _invalidate_file_meta(self, workspace_id: str) -> None:
        prefix = f"{workspace_id}:"
        for key in [key for key in self._file_meta_cache if key.startswith(prefix)]:
            self._file_meta_cache.pop(key, None)

    async def _execute_in_sandbox(
        self,
        tool_name: str,
        args: dict,
        user_id: str,
        session_id: str,
        workspace_id: str | None = None,
        workspace_slug: str | None = None,
    ) -> str | SandboxToolOutput:
        """Execute a tool inside the user's sandbox container."""
        # workspace_id is required for stateless sandbox; fall back to user_id for compat
        ws_id = workspace_id or user_id
        # workspace_slug is required; fall back to "default" for backward compat
        ws_slug = workspace_slug or "default"
        sandbox = await self.sandbox_mgr.get_or_create(user_id, session_id, ws_id, ws_slug)
        if tool_name in {"read_document", "document_search", "render_document", "view_image"}:
            return await self._execute_document_tool(sandbox, tool_name, args, ws_id, ws_slug)
        # Only arbitrary code needs a before/after scan; direct file writes
        # report their own change instead of walking the whole workspace twice.
        tracked = tool_name in {"run_shell", "run_code"}
        before = await self._workspace_manifest(sandbox, ws_slug) if tracked else {}

        async def finish(
            text: str, *, success: bool = True, error: str | None = None,
        ) -> SandboxToolOutput:
            after = await self._workspace_manifest(sandbox, ws_slug)
            return SandboxToolOutput(
                text=text,
                success=success,
                error=error,
                file_changes=(
                    self._diff_workspace_files(before, after, ws_id)
                    if before is not None and after is not None
                    else []
                ),
            )

        if tool_name in {"run_shell", "run_code"}:
            if tool_name == "run_shell":
                # SandboxManager already passes this command to bash -c.
                result = await self.sandbox_mgr.execute(
                    sandbox, args.get("command", ""),
                    timeout=settings.sandbox.command_timeout,
                )
            else:
                result = await self._run_code(sandbox, args)
            output = self._format_exec_result(result)
            success = result.exit_code == 0
            return await finish(output, success=success, error=None if success else output)

        elif tool_name == "read_file":
            path = self._sandbox_path(args["path"], ws_slug)
            if "offset_chars" in args or "limit_chars" in args:
                offset_chars = args.get("offset_chars", 0)
                limit_chars = args.get("limit_chars", 20000)
                if not isinstance(offset_chars, int) or offset_chars < 0:
                    raise ValueError("offset_chars must be a non-negative integer")
                if not isinstance(limit_chars, int) or not 1 <= limit_chars <= 40000:
                    raise ValueError("limit_chars must be an integer between 1 and 40000")
                return await self._read_file_chars(sandbox, path, offset_chars, limit_chars, ws_slug)
            offset = args.get("offset")
            limit = args.get("limit", 200)

            # Size guard: check file size before reading
            file_size = await self._get_file_size(sandbox, path, ws_slug)
            if file_size is not None and file_size > self.SAFE_READ_LIMIT:
                if offset is None:
                    preview = await self._read_file_range(sandbox, path, 0, 20, ws_slug)
                    return (
                        f"⚠️ 文件 {path} 大小为 {file_size:,} 字节 ({file_size / (1024*1024):.1f} MB)，"
                        f"超过安全读取上限 ({self.SAFE_READ_LIMIT:,} 字节)。\n\n"
                        f"请使用以下方式访问：\n"
                        f"- read_file 指定 offset 和 limit 参数读取特定行范围\n"
                        f"- file_grep 搜索特定内容\n"
                        f"- file_query 执行 SQL 查询（结构化文件）\n"
                        f"- file_info 获取文件结构概览\n\n"
                        f"文件前 20 行预览:\n{preview}"
                    )

            return await self._read_file_range(sandbox, path, offset or 0, limit, ws_slug)

        elif tool_name == "write_file":
            path = self._sandbox_path(args["path"], ws_slug)
            content = args["content"]
            # Use base64 to avoid shell escaping issues
            import base64

            b64_content = base64.b64encode(content.encode()).decode()
            qp = self._qpath(path, ws_slug)
            cmd = (
                f"if [ -e {qp} ]; then printf '__AGENT_PLATFORM_EXISTING__\\n'; fi; "
                f"mkdir -p $(dirname {qp}) && "
                f"echo '{b64_content}' | base64 -d > {qp}"
            )
            result = await self.sandbox_mgr.execute(sandbox, cmd)
            if result.exit_code != 0:
                output = self._format_exec_result(result)
                return SandboxToolOutput(text=output, success=False, error=output)
            return SandboxToolOutput(
                text=f"Written to {path}",
                file_changes=[{
                    "action": (
                        "modified" if "__AGENT_PLATFORM_EXISTING__" in result.stdout else "created"
                    ),
                    "workspace_id": str(ws_id),
                    "path": path,
                    "filename": posixpath.basename(path),
                    "mime_type": mimetypes.guess_type(path)[0] or "application/octet-stream",
                    "size": len(content.encode()),
                }],
            )

        elif tool_name == "edit_file":
            path = self._sandbox_path(args["path"], ws_slug)
            old_str = args["old_str"]
            new_str = args["new_str"]
            output, edited = await self._edit_file_in_sandbox(
                sandbox, path, old_str, new_str, ws_slug
            )
            if not edited:
                return SandboxToolOutput(text=output, success=False, error=output)
            size = await self._get_file_size(sandbox, path, ws_slug)
            return SandboxToolOutput(
                text=output,
                file_changes=[{
                    "action": "modified",
                    "workspace_id": str(ws_id),
                    "path": path,
                    "filename": posixpath.basename(path),
                    "mime_type": mimetypes.guess_type(path)[0] or "application/octet-stream",
                    "size": size or 0,
                }],
            )

        elif tool_name == "list_directory":
            path = self._sandbox_path(args.get("path", "."), ws_slug)
            result = await self.sandbox_mgr.execute(sandbox, f"ls -la {self._qpath(path, ws_slug)}")
            return self._format_exec_result(result)

        elif tool_name == "file_info":
            path = self._sandbox_path(args["path"], ws_slug)
            cache_key = f"{ws_id}:{ws_slug}:{path}"
            cached = self._file_meta_cache.get(cache_key)
            if cached is not None:
                return self._format_file_meta(cached)
            meta = await self._analyze_file(sandbox, path, ws_slug)
            self._cache_file_meta(cache_key, meta)
            return self._format_file_meta(meta)

        elif tool_name == "file_grep":
            path = self._sandbox_path(args["path"], ws_slug)
            pattern = args["pattern"]
            context_lines = min(args.get("context_lines", 2), 10)
            max_matches = min(args.get("max_matches", 20), 100)
            ignore_case = args.get("ignore_case", True)
            return await self._file_grep(sandbox, path, pattern, context_lines, max_matches, ignore_case, ws_slug)

        elif tool_name == "file_query":
            path = self._sandbox_path(args["path"], ws_slug)
            query = args["query"]
            self._validate_sql(query)
            return await self._file_query(sandbox, path, query, ws_slug)

        elif tool_name == "read_pdf":
            path = self._sandbox_path(args.get("path") or args.get("file_path") or "", ws_slug)
            return await self._read_pdf(
                sandbox, path, args.get("start_page"), args.get("end_page"), ws_slug
            )

        else:
            return f"Unknown sandbox tool: {tool_name}"

    async def _execute_document_tool(
        self, sandbox, tool_name: str, args: dict, workspace_id: str, workspace_slug: str,
    ) -> SandboxToolOutput:
        """Run the parser inside the sandbox, keeping raw image data out of tool text."""
        import base64
        from pathlib import Path

        if not workspace_slug or "/" in workspace_slug or workspace_slug in {".", ".."}:
            raise SecurityError("Invalid workspace slug")
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError("path must be a nonempty workspace file path")
        root = f"/workspace/{workspace_slug}"
        # Absolute paths must name THIS workspace; never reinterpret another user's root.
        if posixpath.isabs(raw_path):
            if not raw_path.startswith(root + "/"):
                raise SecurityError("File is outside the current workspace")
            relative = raw_path[len(root) + 1:]
        else:
            relative = raw_path
        relative = posixpath.normpath(relative)
        if relative == ".." or relative.startswith("../"):
            raise SecurityError("File is outside the current workspace")
        request = {"operation": tool_name, "root": root, "args": {**args, "path": relative}}
        encoded_request = base64.b64encode(json.dumps(request).encode()).decode()
        script = Path(__file__).with_name("document_runtime.py").read_bytes()
        encoded_script = base64.b64encode(script).decode()
        launcher = f"import base64; exec(compile(base64.b64decode('{encoded_script}'), '<document-worker>', 'exec'))"
        result = await self.sandbox_mgr.execute(
            sandbox, f"python3 -c {shlex.quote(launcher)} {shlex.quote(encoded_request)}",
        )
        try:
            payload = json.loads(result.stdout)
        except (TypeError, ValueError):
            raise ValueError("Document worker failed; verify document dependencies in the sandbox image")
        if result.exit_code != 0 or payload.get("error"):
            raise ValueError(payload.get("error") or "Document worker failed")
        metadata = payload["result"]
        changes = []
        if tool_name == "render_document":
            for item in metadata["files"]:
                path = item["path"]
                # File-change events use the same shape as other sandbox artifacts.
                size = await self._get_file_size(sandbox, path, workspace_slug)
                changes.append({"path": path, "filename": posixpath.basename(path),
                                "action": "created", "size": size or 0,
                                "mime_type": "image/png", "workspace_id": workspace_id})
        return SandboxToolOutput(
            text=json.dumps(metadata, ensure_ascii=False), file_changes=changes,
            image_data=payload.get("image") if tool_name == "view_image" else None,
        )

    # ---- File helpers ----

    async def _workspace_manifest(
        self, sandbox, workspace_slug: str
    ) -> dict[str, tuple[int, int]] | None:
        """Return lightweight file metadata for user-authored workspace files."""
        root = f"/workspace/{workspace_slug}"
        script = """
import json, os, sys
root = sys.argv[1]
skip = {'.git', 'node_modules', '.venv', '__pycache__', '.cache', 'dist', 'build'}
files = {}
for current, dirs, names in os.walk(root):
    dirs[:] = [name for name in dirs if name not in skip]
    for name in names:
        full = os.path.join(current, name)
        if os.path.islink(full):
            continue
        try:
            stat = os.stat(full, follow_symlinks=False)
        except OSError:
            continue
        files[os.path.relpath(full, root)] = [stat.st_size, stat.st_mtime_ns]
print(json.dumps(files, ensure_ascii=False))
"""
        result = await self.sandbox_mgr.execute(sandbox, f"python3 -c {shlex.quote(script)} {shlex.quote(root)}")
        if result.exit_code != 0:
            logger.warning("workspace_manifest_failed", error=result.stderr[:500])
            return None
        try:
            raw = json.loads(result.stdout or "{}")
            return {path: (int(meta[0]), int(meta[1])) for path, meta in raw.items()}
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning("workspace_manifest_invalid", output=result.stdout[:500])
            return None

    @staticmethod
    def _diff_workspace_files(
        before: dict[str, tuple[int, int]],
        after: dict[str, tuple[int, int]],
        workspace_id: str,
    ) -> list[dict]:
        changes: list[dict] = []
        for path in sorted(before.keys() | after.keys()):
            if path not in before:
                action = "created"
            elif path not in after:
                action = "deleted"
            elif before[path] != after[path]:
                action = "modified"
            else:
                continue
            mime_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            changes.append({
                "action": action,
                "workspace_id": str(workspace_id),
                "path": path,
                "filename": posixpath.basename(path),
                "mime_type": mime_type,
                "size": after[path][0] if path in after else before[path][0],
            })
        return changes

    @staticmethod
    def _sandbox_path(path: str, workspace_slug: str | None = None) -> str:
        """Normalize a file path for sandbox commands.

        Accepts both relative (uploads/file.csv) and absolute
        (/workspace/uploads/file.csv or /workspace/{slug}/uploads/file.csv) forms,
        always returning a path relative to the workspace directory.

        Args:
            path: The file path to normalize
            workspace_slug: If provided, strips /workspace/{slug}/ prefix
        """
        p = path
        if workspace_slug:
            prefix = f"/workspace/{workspace_slug}/"
            if p.startswith(prefix):
                p = p[len(prefix):]
            elif p == f"/workspace/{workspace_slug}":
                p = ""
        if p.startswith("/workspace/"):
            p = p[len("/workspace/"):]
        elif p == "/workspace":
            p = ""
        return p.lstrip("/")

    @staticmethod
    def _qpath(path: str, workspace_slug: str | None = None) -> str:
        """Shell-quote a workspace path for safe interpolation into commands.

        Handles spaces and special characters in filenames and prevents
        shell injection. ``path`` is relative to /workspace/{workspace_slug}.

        Args:
            path: Relative path within workspace
            workspace_slug: Directory name in sandbox
        """
        import shlex

        if workspace_slug:
            return shlex.quote(f"/workspace/{workspace_slug}/{path}")
        return shlex.quote(f"/workspace/{path}")

    async def _get_file_size(self, sandbox, path: str, workspace_slug: str | None = None) -> int | None:
        """Get file size in bytes, or None if file doesn't exist."""
        result = await self.sandbox_mgr.execute(
            sandbox, f"stat -c%s {self._qpath(path, workspace_slug)} 2>/dev/null || echo ''"
        )
        try:
            return int(result.stdout.strip())
        except (ValueError, TypeError):
            return None

    async def _read_file_range(
        self, sandbox, path: str, offset: int, limit: int, workspace_slug: str | None = None,
    ) -> str:
        """Read a line range from a file using sed, with its total line count."""
        limit = min(limit, 500)
        # sed -n 'start,endp' — line numbers are 1-based in sed
        start = offset + 1
        end = offset + limit
        qp = self._qpath(path, workspace_slug)
        result = await self.sandbox_mgr.execute(
            sandbox,
            f"sed -n '{start},{end}p' {qp}; printf '\\n---AGENT-PLATFORM-LINES---\\n'; wc -l < {qp} 2>/dev/null || echo 0",
        )
        body, marker, count_text = result.stdout.rpartition("\n---AGENT-PLATFORM-LINES---\n")
        if not marker:
            body = result.stdout
        parts = []
        if body:
            parts.append(body)
        if result.stderr:
            parts.append(f"[stderr]\n{result.stderr}")
        if result.exit_code != 0:
            parts.append(f"[exit code: {result.exit_code}]")
        output = "\n".join(parts) if parts else "(no output)"
        try:
            total_lines = int(count_text.strip())
        except (ValueError, TypeError):
            total_lines = 0
        position = f"\n[第 {offset + 1}-{offset + limit} 行 / 共 {total_lines:,} 行]"
        return output + position

    async def _read_file_chars(
        self, sandbox, path: str, offset: int, limit: int, workspace_slug: str,
    ) -> str:
        """Page UTF-8 text, including single-line JSON, without loading it all."""
        script = """
import sys
offset, limit = int(sys.argv[2]), int(sys.argv[3])
with open(sys.argv[1], encoding='utf-8', errors='replace', newline='') as f:
    remaining = offset
    while remaining:
        chunk = f.read(min(remaining, 65536))
        if not chunk:
            break
        remaining -= len(chunk)
    text = f.read(limit)
    more = bool(f.read(1))
sys.stdout.write(text)
sys.stdout.write('\\n[Characters %d-%d; %s]' % (
    offset, offset + len(text),
    'continue with offset_chars=%d' % (offset + len(text)) if more else 'end of file'))
"""
        result = await self.sandbox_mgr.execute(
            sandbox, f"python3 -c {shlex.quote(script)} {self._qpath(path, workspace_slug)} {offset} {limit}",
        )
        return self._format_exec_result(result)

    async def _file_grep(
        self, sandbox, path: str, pattern: str,
        context_lines: int, max_matches: int, ignore_case: bool,
        workspace_slug: str | None = None,
    ) -> str:
        """Search a file using grep with context lines."""
        # Escape single quotes in pattern for shell
        escaped_pattern = pattern.replace("'", "'\"'\"'")
        flags = "-i" if ignore_case else ""
        cmd = (
            f"grep -n {flags} -A {context_lines} -B {context_lines} "
            f"-m {max_matches} '{escaped_pattern}' {self._qpath(path, workspace_slug)}"
        )
        result = await self.sandbox_mgr.execute(sandbox, cmd)
        output = self._format_exec_result(result)
        if result.exit_code == 1 and not result.stdout:
            return f"No matches found for pattern: {pattern}"
        if not output.strip():
            return f"No matches found for pattern: {pattern}"
        return output

    MAX_QUERY_ROWS = 10_000

    async def _file_query(
        self, sandbox, path: str, query: str, workspace_slug: str | None = None,
    ) -> str:
        """Execute a read-only DuckDB query with the file exposed as table `data`."""
        lower = path.lower()
        if lower.endswith(".tsv"):
            kind = "tsv"
        elif lower.endswith(".csv"):
            kind = "csv"
        elif lower.endswith((".json", ".jsonl", ".ndjson")):
            kind = "json"
        else:
            return (
                f"file_query supports CSV/TSV and JSON/JSONL files; '{path}' has an "
                "unsupported extension. Use file_grep or read_file instead."
            )

        ws_path = f"/workspace/{workspace_slug}/{path}" if workspace_slug else f"/workspace/{path}"
        if kind == "json":
            reader = f"read_json_auto({ws_path!r})"
        elif kind == "tsv":
            reader = f"read_csv_auto({ws_path!r}, delim='\\t')"
        else:
            reader = f"read_csv_auto({ws_path!r})"

        # Query is passed as argv so it never gets interpolated into shell syntax.
        script = f"""
import csv, sys
import duckdb

query, max_rows = sys.argv[1], int(sys.argv[2])
try:
    con = duckdb.connect()
    con.execute("CREATE VIEW data AS SELECT * FROM {reader}")
    result = con.execute(query)
    columns = [d[0] for d in (result.description or ())]
    rows = result.fetchmany(max_rows + 1)
except Exception as exc:
    print(f'Query failed: {{exc}}', file=sys.stderr)
    sys.exit(1)

writer = csv.writer(sys.stdout)
if columns:
    writer.writerow(columns)
writer.writerows(rows[:max_rows])
if len(rows) > max_rows:
    print(f'\\n[showing first {{max_rows}} rows]')
"""
        result = await self.sandbox_mgr.execute(
            sandbox,
            f"python3 -c {shlex.quote(script)} "
            f"{shlex.quote(query)} {self.MAX_QUERY_ROWS}",
        )
        output = self._format_exec_result(result)
        if not output.strip():
            return "(empty result)"
        return output

    @staticmethod
    def _validate_sql(query: str) -> None:
        """Only allow SELECT queries. Block DDL, DML, DCL, and PRAGMA."""
        cleaned = query.strip().upper()
        if not cleaned.startswith("SELECT"):
            raise SecurityError("只允许 SELECT 查询")
        forbidden = [
            "INSERT", "UPDATE", "DELETE", "DROP", "CREATE", "ALTER",
            "TRUNCATE", "GRANT", "REVOKE", "PRAGMA", "ATTACH", "DETACH",
            "EXPORT", "IMPORT", "COPY", "CALL", "EXECUTE", "VACUUM",
        ]
        # Use word-boundary check to avoid false positives (e.g. "SELECT * FROM order_updates")
        for kw in forbidden:
            if re.search(rf'\b{kw}\b', cleaned):
                raise SecurityError(f"SQL 中禁止使用 {kw}（只允许 SELECT 查询）")

    async def _analyze_file(self, sandbox, path: str, workspace_slug: str | None = None) -> dict:
        """Analyze a file in the sandbox and return structured metadata."""
        meta: dict = {
            "path": path,
            "file_type": "unknown",
            "byte_size": 0,
            "line_count": None,
            "encoding": "utf-8",
            "preview": "",
        }

        # One probe instead of five separate sandbox round trips.
        qp = self._qpath(path, workspace_slug)
        probe = await self.sandbox_mgr.execute(
            sandbox,
            f"stat -c%s {qp} 2>/dev/null || echo ''; printf '\\n---AGENT-PLATFORM-META---\\n'; "
            f"file -b --mime-type {qp} 2>/dev/null || echo ''; printf '\\n---AGENT-PLATFORM-META---\\n'; "
            f"file -b --mime-encoding {qp} 2>/dev/null || echo ''; printf '\\n---AGENT-PLATFORM-META---\\n'; "
            f"wc -l < {qp} 2>/dev/null || echo 0; printf '\\n---AGENT-PLATFORM-META---\\n'; "
            f"head -30 {qp} 2>/dev/null | cut -c1-2000",
        )
        raw_size, mime, encoding, line_count, preview = (
            probe.stdout.split("\n---AGENT-PLATFORM-META---\n", 4) + [""] * 4
        )[:5]

        try:
            meta["byte_size"] = int(raw_size.strip())
        except (TypeError, ValueError):
            pass

        mime = mime.strip()
        if not mime:
            mime, _ = mimetypes.guess_type(path)
            mime = mime or "application/octet-stream"
        meta["mime"] = mime

        try:
            meta["line_count"] = int(line_count.strip())
        except (TypeError, ValueError):
            pass

        if encoding.strip():
            meta["encoding"] = encoding.strip()

        meta["preview"] = preview.rstrip()

        # Type-specific analysis
        if mime == "text/csv" or path.lower().endswith((".csv", ".tsv")):
            meta["file_type"] = "csv"
            meta["csv_delimiter"] = "\t" if path.lower().endswith(".tsv") else ","
            meta.update(await self._analyze_csv(sandbox, path, workspace_slug))
        elif mime == "application/json" or path.lower().endswith(".json"):
            meta["file_type"] = "json"
            meta.update(await self._analyze_json(sandbox, path, workspace_slug))
        elif path.lower().endswith(".jsonl"):
            meta["file_type"] = "jsonl"
            meta.update(await self._analyze_jsonl(sandbox, path, workspace_slug))
        elif mime == "application/pdf" or path.lower().endswith(".pdf"):
            meta["file_type"] = "pdf"
            meta.update(await self._analyze_pdf(sandbox, path, workspace_slug))
        elif mime and mime.startswith("text/"):
            meta["file_type"] = "text"
        elif path.lower().endswith((".zip", ".tar", ".tar.gz", ".tgz")):
            meta["file_type"] = "archive"
            meta.update(await self._analyze_archive(sandbox, path, workspace_slug))
        elif path.lower().endswith(".log"):
            meta["file_type"] = "log"

        return meta

    async def _analyze_csv(self, sandbox, path: str, workspace_slug: str | None = None) -> dict:
        """Analyze CSV file structure."""
        import base64

        ws_path = f"/workspace/{workspace_slug}/{path}" if workspace_slug else f"/workspace/{path}"
        result: dict = {"csv_columns": []}
        try:
            py_script = f"""
import csv, io, sys
path = {ws_path!r}
with open(path, 'r', errors='replace') as f:
    sample = f.read(65536)
dialect = csv.Sniffer().sniff(sample, delimiters=',;\\t|')
reader = csv.reader(io.StringIO(sample), dialect)
headers = next(reader)
rows = list(reader)
print("headers:", '|'.join(headers))
print("row_count_sample:", len(rows))
for i, h in enumerate(headers):
    vals = [r[i] for r in rows[:100] if i < len(r) and r[i].strip()]
    unique_count = len(set(vals[:50]))
    print(f"col:{{h}}|unique:{{unique_count}}|sample:{{';;'.join(vals[:3])}}")
"""
            b64 = base64.b64encode(py_script.encode()).decode()
            r = await self.sandbox_mgr.execute(
                sandbox,
                f"echo '{b64}' | base64 -d | python3 2>/dev/null || echo 'CSV_PARSE_ERROR'"
            )
            output = r.stdout.strip()
            if "CSV_PARSE_ERROR" in output:
                # Fallback: just read header line
                r2 = await self.sandbox_mgr.execute(
                    sandbox, f"head -1 {self._qpath(path, workspace_slug)}"
                )
                headers = r2.stdout.strip().split(",")
                result["csv_columns"] = [
                    {"name": h.strip(), "unique_values": None, "samples": []}
                    for h in headers
                ]
                return result

            for line in output.split("\n"):
                if line.startswith("headers:"):
                    pass  # Already parsed
                elif line.startswith("col:"):
                    parts = line[4:].split("|")
                    col_info = {}
                    for p in parts:
                        if p.startswith("unique:"):
                            col_info["unique_values"] = int(p.split(":", 1)[1])
                        elif p.startswith("sample:"):
                            col_info["samples"] = p.split(":", 1)[1].split(";;")
                    result["csv_columns"].append(col_info)
        except Exception:
            pass
        return result

    async def _analyze_json(self, sandbox, path: str, workspace_slug: str | None = None) -> dict:
        """Analyze JSON file structure."""
        import base64

        ws_path = f"/workspace/{workspace_slug}/{path}" if workspace_slug else f"/workspace/{path}"
        result: dict = {"json_top_type": "unknown"}
        try:
            py_script = f"""
import json
with open({ws_path!r}, 'r') as f:
    data = json.load(f)
t = type(data).__name__
print(f"top_type:{{t}}")
if isinstance(data, dict):
    print(f"keys:{{'|'.join(list(data.keys())[:20])}}")
    print(f"key_count:{{len(data)}}")
elif isinstance(data, list):
    print(f"array_length:{{len(data)}}")
    if len(data) > 0 and isinstance(data[0], dict):
        print(f"item_keys:{{'|'.join(list(data[0].keys())[:20])}}")
"""
            b64 = base64.b64encode(py_script.encode()).decode()
            r = await self.sandbox_mgr.execute(
                sandbox,
                f"echo '{b64}' | base64 -d | python3 2>/dev/null || echo 'JSON_PARSE_ERROR'"
            )
            output = r.stdout.strip()
            for line in output.split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    result[k.strip()] = v.strip()
        except Exception:
            pass
        return result

    async def _analyze_jsonl(self, sandbox, path: str, workspace_slug: str | None = None) -> dict:
        """Analyze JSONL file structure."""
        result: dict = {}
        try:
            r = await self.sandbox_mgr.execute(
                sandbox, f"head -1 {self._qpath(path, workspace_slug)} | python3 -c "
                f"\"import sys,json; d=json.loads(sys.stdin.read()); "
                f"print('keys:'+'|'.join(list(d.keys())[:20]))\" 2>/dev/null || echo ''"
            )
            if "keys:" in r.stdout:
                result["item_keys"] = r.stdout.strip().split(":", 1)[1]
        except Exception:
            pass
        return result

    async def _analyze_pdf(self, sandbox, path: str, workspace_slug: str | None = None) -> dict:
        """Analyze PDF file metadata."""
        result: dict = {}
        try:
            r = await self.sandbox_mgr.execute(
                sandbox, f"pdfinfo {self._qpath(path, workspace_slug)} 2>/dev/null || echo ''"
            )
            for line in r.stdout.strip().split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    k = k.strip().lower().replace(" ", "_")
                    result[k] = v.strip()
        except Exception:
            pass
        return result

    async def _read_pdf(
        self,
        sandbox,
        path: str,
        start_page: int | None,
        end_page: int | None,
        workspace_slug: str | None = None,
    ) -> str:
        """Extract text from a PDF using pdftotext (poppler-utils)."""
        if not path:
            return "缺少参数 path（PDF 文件相对 /workspace 的路径）。"

        # Coerce page args to ints; ignore anything non-numeric so it can
        # never be interpolated into the shell command unsanitized.
        def _coerce(v):
            try:
                n = int(v)
                return n if n > 0 else None
            except (TypeError, ValueError):
                return None

        start = _coerce(start_page)
        end = _coerce(end_page)

        range_flags = ""
        if start is not None:
            range_flags += f" -f {start}"
        if end is not None:
            range_flags += f" -l {end}"

        # -layout preserves the visual column/table layout; write to stdout (-)
        quoted = self._qpath(path, workspace_slug)
        result = await self.sandbox_mgr.execute(
            sandbox,
            f"pdftotext -layout{range_flags} {quoted} - 2>&1",
        )
        if result.exit_code != 0:
            return self._format_exec_result(result)

        text = result.stdout.strip()
        if not text:
            return (
                f"未从 {path} 提取到文本。该 PDF 可能是扫描件/纯图片，"
                f"需要 OCR 才能读取内容。"
            )

        header = f"PDF 文本提取: {path}"
        if start is not None or end is not None:
            header += f" (页 {start or 1}–{end or '末'})"
        return self._truncate(f"{header}\n\n{text}")

    async def _analyze_archive(self, sandbox, path: str, workspace_slug: str | None = None) -> dict:
        """Analyze archive file structure."""
        result: dict = {"file_tree": []}
        try:
            ext = path.lower()
            qp = self._qpath(path, workspace_slug)
            if ext.endswith(".zip"):
                cmd = f"unzip -l {qp} 2>/dev/null | tail -n +4 | head -100"
            elif ext.endswith((".tar.gz", ".tgz")):
                cmd = f"tar tzf {qp} 2>/dev/null | head -100"
            else:
                cmd = f"tar tf {qp} 2>/dev/null | head -100"
            r = await self.sandbox_mgr.execute(sandbox, cmd)
            tree = [line.strip() for line in r.stdout.strip().split("\n") if line.strip()]
            result["file_tree"] = tree
            result["file_count"] = len(tree)
        except Exception:
            pass
        return result

    @staticmethod
    def _format_file_meta(meta: dict) -> str:
        """Format file metadata as a readable string."""
        lines = [
            f"文件: {meta.get('path', 'unknown')}",
            f"类型: {meta.get('file_type', 'unknown')}",
            f"大小: {meta.get('byte_size', 0):,} 字节 ({meta.get('byte_size', 0) / (1024*1024):.1f} MB)",
        ]
        if meta.get("mime"):
            lines.append(f"MIME: {meta['mime']}")
        if meta.get("encoding"):
            lines.append(f"编码: {meta['encoding']}")
        if meta.get("line_count") is not None:
            lines.append(f"行数: {meta['line_count']:,}")

        # CSV-specific
        if meta.get("csv_columns"):
            lines.append(f"\n列信息 ({len(meta['csv_columns'])} 列):")
            for i, col in enumerate(meta["csv_columns"]):
                name = col.get("name", f"col_{i}")
                unique = col.get("unique_values")
                samples = col.get("samples", [])
                extra = ""
                if unique is not None:
                    extra += f" (唯一值约 {unique})"
                if samples:
                    extra += f" 示例: {', '.join(samples[:2])}"
                lines.append(f"  {i+1}. {name}{extra}")

        # JSON-specific
        if meta.get("json_top_type"):
            lines.append(f"\nJSON 顶层类型: {meta['json_top_type']}")
        if meta.get("keys"):
            lines.append(f"字段: {meta['keys']}")
        if meta.get("array_length"):
            lines.append(f"数组长度: {meta['array_length']}")
        if meta.get("item_keys"):
            lines.append(f"元素字段: {meta['item_keys']}")

        # PDF-specific
        if meta.get("pages"):
            lines.append(f"\nPDF 页数: {meta.get('pages')}")
        if meta.get("title"):
            lines.append(f"标题: {meta.get('title')}")

        # Archive-specific
        if meta.get("file_count") is not None:
            lines.append(f"\n压缩包包含 {meta.get('file_count')}+ 个文件")
        tree = meta.get("file_tree", [])
        if tree:
            lines.append("文件列表 (前100):")
            for f in tree[:20]:
                lines.append(f"  {f}")
            if len(tree) > 20:
                lines.append(f"  ... 还有 {len(tree) - 20} 个文件")

        if meta.get("preview"):
            preview = meta["preview"]
            if len(preview) > 2000:
                preview = preview[:2000] + "\n... [预览截断]"
            lines.append(f"\n预览:\n{preview}")

        return "\n".join(lines)

    async def _run_code(self, sandbox, args: dict) -> ExecResult:
        """Write code to a temp file and execute it in the sandbox."""
        import base64

        code = args.get("code", "")
        language = args.get("language", "python")

        ext = {"python": ".py", "javascript": ".js", "bash": ".sh"}.get(language, ".txt")
        filename = f"/tmp/_agent_code_{uuid4().hex}{ext}"
        b64_code = base64.b64encode(code.encode()).decode()
        run_cmd = {
            "python": f"python3 {filename}",
            "javascript": f"node {filename}",
            "bash": f"bash {filename}",
        }.get(language, f"cat {filename}")

        # One exec owns creation, execution and cleanup of this invocation's
        # private file; code and input remain valid for multiline programs.
        command = (
            f"trap 'rm -f {filename}' EXIT; "
            f"(umask 077; printf %s '{b64_code}' | base64 -d > {filename}) && {run_cmd}"
        )
        return await self.sandbox_mgr.execute(sandbox, command, cleanup_file=filename)

    async def _edit_file_in_sandbox(self, sandbox, path: str, old_str: str, new_str: str, workspace_slug: str | None = None) -> tuple[str, bool]:
        """
        Edit a file by reading, replacing, and writing back.

        Uses Python inside the sandbox for reliable string replacement
        (avoids fragile sed escaping).
        """
        ws_path = f"/workspace/{workspace_slug}/{path}" if workspace_slug else f"/workspace/{path}"
        # Use Python for reliable string replacement
        python_code = f"""
import sys
path = {ws_path!r}
try:
    with open(path, 'r') as f:
        content = f.read()
    old = {old_str!r}
    new = {new_str!r}
    if old not in content:
        print(f'ERROR: old_str not found in {{path}}', file=sys.stderr)
        sys.exit(1)
    content = content.replace(old, new, 1)
    with open(path, 'w') as f:
        f.write(content)
    print(f'Edited {{path}} successfully')
except Exception as e:
    print(f'ERROR: {{e}}', file=sys.stderr)
    sys.exit(1)
"""
        result = await self.sandbox_mgr.execute(sandbox, f"python3 -c {shlex.quote(python_code)}")
        return self._format_exec_result(result), result.exit_code == 0

    async def _execute_direct(
        self,
        tool_name: str,
        args: dict,
        user_id: str,
        session_id: str,
        delegation: DelegationContext | None = None,
        event_queue: asyncio.Queue | None = None,
        tool_call_id: str | None = None,
        workspace_id: str | None = None,
        workspace_slug: str | None = None,
        allowed_tools: set[str] | None = None,
    ) -> str:
        """Execute a non-sandbox tool via registered direct handlers."""
        handler = self.direct_handlers.get(tool_name)
        if handler:
            return await handler(
                args,
                user_id,
                session_id,
                delegation=delegation,
                tool_executor=self,
                event_queue=event_queue,
                tool_call_id=tool_call_id,
                workspace_id=workspace_id,
                workspace_slug=workspace_slug,
                allowed_tools=allowed_tools,
            )
        return f"Tool '{tool_name}' is not yet implemented."

    # ---- Helpers ----

    @staticmethod
    def _format_exec_result(result) -> str:
        """Format sandbox ExecResult into a human-readable string."""
        parts = []
        if getattr(result, "output_truncated", False):
            parts.append(ToolExecutor._CAPTURE_NOTICE)
        if result.stdout:
            parts.append(result.stdout)
        if result.stderr:
            parts.append(f"[stderr]\n{result.stderr}")
        if result.exit_code != 0:
            parts.append(f"[exit code: {result.exit_code}]")
        output = "\n".join(parts) if parts else "(no output)"
        return output
