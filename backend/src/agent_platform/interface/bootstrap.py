"""Business registration and optional integrations used by application startup."""

from __future__ import annotations

import asyncio
from functools import partial

import structlog
from fastapi import FastAPI
from sqlalchemy import select

from agent_platform.artifacts.webpage import ARTIFACT_HANDLERS
from agent_platform.channels.access import notification_binding
from agent_platform.channels.cron_notify import (
    CRON_RESPOND_TOOL_NAME,
    NOTIFY_CHANNEL_TOOL_NAME,
    handle_cron_respond,
    handle_notify_channel,
)
from agent_platform.channels.file_send import SEND_FILE_TOOL_NAME, handle_send_file
from agent_platform.core.execution_scope import ExecutionAccessError
from agent_platform.cron_jobs.executor import execute_cron_job
from agent_platform.cron_jobs.handlers import CRON_JOB_HANDLERS
from agent_platform.cron_jobs.scheduler import Scheduler
from agent_platform.db.models import Agent, CronJob, MCPServer, RemoteTool, Tenant
from agent_platform.delegation import DELEGATION_HANDLERS
from agent_platform.graph_knowledge.handlers import GRAPH_HANDLERS
from agent_platform.interaction import INTERACTION_HANDLERS
from agent_platform.knowledge.handlers import KNOWLEDGE_HANDLERS
from agent_platform.memory.handlers import MEMORY_HANDLERS
from agent_platform.pets.smart import ensure_pet_tools_registered
from agent_platform.portrait.handlers import PORTRAIT_HANDLERS
from agent_platform.skills.handlers import SKILL_HANDLERS
from agent_platform.tools import ToolExecutor, ToolRegistry, register_builtin_tools
from agent_platform.tools import web as web_tools
from agent_platform.tools.mcp.manager import MCPManager
from agent_platform.tools.model_catalog import handle_list_models
from agent_platform.tools.runtime_info import handle_get_runtime_info

logger = structlog.get_logger()


def create_tool_executor(sandbox_mgr) -> ToolExecutor:
    registry = ToolRegistry()
    register_builtin_tools(registry)
    executor = ToolExecutor(registry=registry, sandbox_mgr=sandbox_mgr)
    handlers = {
        "get_runtime_info": handle_get_runtime_info,
        "list_models": handle_list_models,
        SEND_FILE_TOOL_NAME: handle_send_file,
        CRON_RESPOND_TOOL_NAME: handle_cron_respond,
        NOTIFY_CHANNEL_TOOL_NAME: handle_notify_channel,
    }
    for group in (
        MEMORY_HANDLERS, SKILL_HANDLERS, KNOWLEDGE_HANDLERS, GRAPH_HANDLERS,
        DELEGATION_HANDLERS, INTERACTION_HANDLERS, PORTRAIT_HANDLERS,
        CRON_JOB_HANDLERS, ARTIFACT_HANDLERS,
    ):
        handlers.update(group)
    for name, handler in handlers.items():
        # These context-bound delivery tools have no globally visible Tool definition.
        permission = "write" if name in {SEND_FILE_TOOL_NAME, CRON_RESPOND_TOOL_NAME, NOTIFY_CHANNEL_TOOL_NAME} else "dangerous"
        executor.register_direct_handler(name, handler, permission_level=permission)
    from agent_platform.browser.tools import register as register_browser_tools
    from agent_platform.cloud_browser.tools import register as register_cloud_browser_tools
    register_browser_tools(executor)
    register_cloud_browser_tools(executor)
    web_tools.register_handlers(executor)
    ensure_pet_tools_registered(executor)
    return executor


async def connect_mcp_servers(manager: MCPManager, factory, *, reconcile: bool = False) -> None:
    """An unreachable integration may degrade startup; cancellation may not."""
    try:
        async with factory() as db:
            result = await db.execute(select(MCPServer).join(Tenant, Tenant.id == MCPServer.tenant_id)
                                      .where(MCPServer.is_active, Tenant.is_active))
            servers = result.scalars().all()
        if reconcile:
            for removed in manager.configured_ids() - {server.id for server in servers}:
                await manager.remove_server(removed)

        async def connect_one(server) -> None:
            from agent_platform.tools.mcp.config import server_config

            try:
                config = server_config(server)
                if reconcile and manager.matches_config(server.id, config):
                    return
                await asyncio.wait_for(manager.add_server(server.id, config), timeout=15)
            except asyncio.CancelledError:
                # Some MCP/anyio timeouts surface as cancellation of the child
                # operation. Never mistake cancellation of the application for it.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                logger.warning("mcp_server_startup_skipped", server_id=str(server.id), name=server.name)
            except TimeoutError:
                logger.warning("mcp_server_startup_skipped", server_id=str(server.id), name=server.name)
            except Exception as error:
                logger.warning("mcp_server_startup_failed", server_id=str(server.id), name=server.name, error=str(error))

        # Independent servers connect concurrently; one slow server no longer
        # adds its full timeout to every other server's startup.
        await asyncio.gather(*(connect_one(server) for server in servers))
    except Exception as error:
        logger.warning("mcp_manager_init_failed", error=str(error))


async def reconcile_integrations(factory, mcp: MCPManager | None, remote) -> None:
    """Converge replicas after credential changes, membership loss and tenant changes."""
    from agent_platform.tools.remote.manager import RemoteToolConfig

    async with factory() as db:
        rows = await db.scalars(select(RemoteTool).join(Tenant, Tenant.id == RemoteTool.tenant_id)
                                .where(RemoteTool.is_active, Tenant.is_active))
        desired = {row.name: row for row in rows}
    for name, _ in remote.list_all_tools():
        if name not in desired:
            await remote.remove_tool(name)
    for name, row in desired.items():
        try:
            config = RemoteToolConfig.from_db(row)
        except ValueError:
            await remote.remove_tool(name)
            logger.warning("remote_tool_credentials_unavailable", tool_id=str(row.id))
            continue
        if remote.get_config(name) != config:
            await remote.update_tool(config)
    if mcp is not None:
        await connect_mcp_servers(mcp, factory, reconcile=True)


async def watch_integrations(factory, mcp: MCPManager | None, remote) -> None:
    while True:
        await asyncio.sleep(10)
        try:
            await reconcile_integrations(factory, mcp, remote)
        except Exception:
            logger.exception("integration_reconciliation_failed")


async def push_cron_result_to_channel(app: FastAPI, db, job, text: str) -> bool:
    manager = getattr(app.state, "channel_connection_manager", None)
    if manager is None:
        logger.warning("cron_job_channel_manager_unavailable", job_id=str(job.id))
        return False
    adapter = manager.get_adapter(job.channel_id)
    if adapter is None:
        logger.warning("cron_job_channel_not_connected", job_id=str(job.id), channel_id=str(job.channel_id))
        return False
    from agent_platform.auth.permissions import visible_filter

    # One-shot and manual jobs may be inactive. Reject revoked or changed recipients
    # and schedules without reinterpreting the original run against a new job.
    current = await db.scalar(select(CronJob.id).join(Agent, Agent.id == CronJob.agent_id).where(
        CronJob.id == job.id, CronJob.tenant_id == job.tenant_id, CronJob.user_id == job.user_id,
        CronJob.agent_id == job.agent_id, CronJob.is_suspended.is_(False),
        CronJob.schedule_version == job.schedule_version, CronJob.channel_id == job.channel_id,
        CronJob.channel_binding_id == job.channel_binding_id,
        Agent.is_active, visible_filter(Agent, job.user_id, job.tenant_id),
    ).with_for_update(read=True, of=[CronJob, Agent]))
    if not current:
        return False
    try:
        binding = await notification_binding(
            db, job.tenant_id, job.user_id, job.channel_id, job.channel_binding_id, lock=True,
        )
    except ExecutionAccessError:
        logger.warning("cron_job_channel_no_binding", job_id=str(job.id))
        return False
    message_id = await adapter.send_to_user(binding.external_id, f"**⏰ {job.name}**\n\n{text}")
    if message_id:
        logger.info("cron_job_channel_pushed", job_id=str(job.id), channel_id=str(job.channel_id))
    else:
        logger.warning("cron_job_channel_push_failed", job_id=str(job.id), channel_id=str(job.channel_id))
    return bool(message_id)


def create_scheduler(app: FastAPI, factory, tool_executor: ToolExecutor) -> Scheduler:
    return Scheduler(factory, executor=partial(
        execute_cron_job,
        tool_executor=tool_executor,
        push_to_channel=partial(push_cron_result_to_channel, app),
    ))
