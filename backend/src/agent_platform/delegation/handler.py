"""Delegate task handler — core logic for multi-agent task dispatching."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.core.agent import AgentLoop, AgentStep, DelegationContext
from agent_platform.core.agent_events import AgentEvent, decode_agent_event, event_payload
from agent_platform.core.chat import ModelUnavailableError, build_agent_provider
from agent_platform.core.config import settings
from agent_platform.core.context import current_agent_id
from agent_platform.core.execution_scope import execution_tenant_id, require_execution_user
from agent_platform.core.prompt import build_system_prompt
from agent_platform.core.runtime_config import AgentRuntimeConfig
from agent_platform.db.connection import get_session_factory, set_db_user
from agent_platform.db.models import (
    Agent,
    AgentRelationship,
    Delegation,
    Session,
)
from agent_platform.memory.service import MemoryService
from agent_platform.skills.service import SkillService
from agent_platform.tools.executor import ToolExecutor

logger = structlog.get_logger()


@dataclass
class DynamicSubAgent:
    """In-memory stand-in for a temporary sub-agent spawned by the parent agent.

    Mirrors the attributes of the ``Agent`` model that the delegation pipeline
    reads, so a dynamically created specialist agent can flow through the same
    tool/prompt/provider build logic without a database row.
    """

    id: UUID
    name: str
    tenant_id: UUID
    description: str | None = None
    icon: str = "rocket"
    system_prompt: str | None = None
    model_id: None = None
    enabled_tools: None = None
    temperature: None = None
    enable_retry: None = None
    max_iterations: None = None
    is_active: bool = True
    skills: list = field(default_factory=list)
    knowledge_bases: list = field(default_factory=list)
    children: list = field(default_factory=list)


def _build_dynamic_agent(child_id: UUID, name: str, role_description: str, tenant_id: UUID) -> DynamicSubAgent:
    """Build an in-memory temporary sub-agent from a role description."""
    return DynamicSubAgent(
        id=child_id,
        name=name,
        tenant_id=tenant_id,
        description=role_description or None,
    )


async def handle_delegate_task(
    arguments: dict,
    user_id: str,
    session_id: str,
    *,
    delegation: DelegationContext | None = None,
    tool_executor: ToolExecutor | None = None,
    tool_call_id: str | None = None,
    allowed_tools: set[str] | None = None,
    **kwargs,
) -> str:
    """
    Handle delegate_task tool call.

    Dispatches a task to a child agent, executing it in an isolated AgentLoop
    with shared sandbox and user memory context.
    """
    if not delegation:
        return "Error: delegation context not available"

    if not tool_executor:
        return "Error: tool executor not available"

    if allowed_tools is None or "delegate_task" not in allowed_tools:
        return "Error: delegation requires an explicit parent tool permission grant"

    child_agent_id = arguments.get("child_agent_id", "")
    role_name = (arguments.get("role_name", "") or "").strip()
    role_description = (arguments.get("role_description", "") or "").strip()
    task = arguments.get("task", "")
    context = arguments.get("context", "")

    if not task:
        return "Error: task is required"

    # Two modes: delegate to an existing child agent (child_agent_id) OR
    # dynamically spawn a temporary specialist sub-agent (role_name/role_description).
    if child_agent_id and (role_name or role_description):
        return "Error: provide either child_agent_id or role_name/role_description, not both"
    if not child_agent_id and not role_name and not role_description:
        return "Error: provide child_agent_id (existing child agent) or role_name/role_description (dynamic spawn)"

    parent_agent_id = delegation.parent_agent_id
    new_depth = delegation.delegation_depth + 1
    max_depth = delegation.max_depth

    # Depth limit check
    if new_depth > max_depth:
        return f"Error: delegation depth limit reached ({max_depth})"

    t_start = time.monotonic()
    factory = get_session_factory()

    async with factory() as db:
        await set_db_user(db, user_id)

        tenant_id = execution_tenant_id(UUID(user_id)) or delegation.tenant_id
        if tenant_id is None:
            return "Error: delegation execution tenant is missing"
        await require_execution_user(db, UUID(user_id), tenant_id)

        # 1. Resolve child agent: existing associated agent or dynamic temp agent
        is_dynamic = False
        if child_agent_id:
            try:
                child_uuid = UUID(child_agent_id)
            except ValueError:
                return f"Error: invalid child_agent_id format: {child_agent_id}"
            bindings = delegation.published_bindings
            child_agent = await _load_child_agent(
                db, child_uuid, parent_agent_id, UUID(user_id), tenant_id,
                published_child_ids=bindings.child_ids if bindings else None,
            )
            if not child_agent:
                return f"Error: child agent {child_agent_id} not found or not related to parent"
            if not child_agent.is_active:
                return f"Error: child agent {child_agent.name} is not active"
        else:
            is_dynamic = True
            child_uuid = uuid4()
            child_name = role_name or (role_description[:24] if role_description else "临时子智能体")
            child_agent = _build_dynamic_agent(child_uuid, child_name, role_description, tenant_id)

        # 2. Create delegation record
        delegation_record = Delegation(
            parent_session_id=UUID(session_id),
            parent_agent_id=parent_agent_id,
            child_agent_id=child_uuid,
            user_id=UUID(user_id),
            depth=new_depth,
            task=task,
            context=context or None,
            status="running",
        )
        db.add(delegation_record)
        await db.commit()

        delegation_id = delegation_record.id
        event_queue = delegation.event_queue

        status = "completed"
        error = None
        final_output = ""
        try:
            # Notify frontend: delegation started
            if event_queue:
                await event_queue.put({
                    "type": "delegation_start",
                    "delegation_id": str(delegation_id),
                    "child_agent_id": str(child_uuid),
                    "child_agent_name": child_agent.name,
                    "child_agent_icon": child_agent.icon,
                    "is_dynamic": is_dynamic,
                    "task": task,
                    "depth": new_depth,
                    "tool_call_id": tool_call_id or "",
                })
                # Push an immediate thinking placeholder so the DelegationCard
                # shows activity right away instead of just a spinner.
                await event_queue.put({
                    "type": "delegation_thinking",
                    "delegation_id": str(delegation_id),
                    "content": "正在分析任务...\n",
                })

            # 3. Build child agent configuration (with inheritance)
            child_tools_list, child_tools_schema = _build_child_tools(
                tool_executor, child_agent, new_depth, max_depth, parent_allowed_tools=allowed_tools
            )

            child_system_prompt = await _build_child_system_prompt(
                db, UUID(user_id), task, child_tools_list, child_agent
            )

            child_provider = await _build_child_provider(db, child_agent)
            if not child_provider:
                raise RuntimeError("No available model for child agent")

            # Resolve workspace: prefer delegation context (fast, no DB query),
            # fall back to parent session, last resort: create new workspace
            from agent_platform.workspaces.service import WorkspaceService

            workspace_id = delegation.workspace_id if delegation else None
            workspace_slug = delegation.workspace_slug if delegation else None
            if not workspace_id:
                parent_session_result = await db.execute(
                    select(Session).where(Session.id == UUID(session_id), Session.user_id == UUID(user_id))
                )
                parent_session = parent_session_result.scalar_one_or_none()
                if parent_session and parent_session.workspace_id:
                    workspace_id = parent_session.workspace_id
                    # Fetch slug for this workspace
                    ws_obj = await WorkspaceService.get_workspace(db, workspace_id, UUID(user_id), tenant_id=tenant_id)
                    if not ws_obj:
                        raise ValueError("工作区不属于执行租户")
                    workspace_slug = ws_obj.slug
                else:
                    # Fallback: create a dedicated per-session workspace
                    ws_name = (parent_session.title if parent_session else None) or "Delegation Session"
                    ws = await WorkspaceService.create_workspace(db, UUID(user_id), ws_name, tenant_id=tenant_id)
                    workspace_id = ws.id
                    workspace_slug = ws.slug
                    if parent_session:
                        parent_session.workspace_id = ws.id
                        await db.flush()

            # 4. Create child AgentLoop (propagate workspace_id for nested delegation)
            child_delegation = DelegationContext(
                parent_agent_id=child_uuid,
                tenant_id=tenant_id,
                delegation_depth=new_depth,
                max_depth=max_depth,
                event_queue=event_queue,
                workspace_id=workspace_id,
                workspace_slug=workspace_slug,
            )

            from agent_platform.core.chat import resolve_trust_level

            child_loop = AgentLoop(
                execution_tenant_id=tenant_id,
                provider=child_provider,
                tool_executor=tool_executor,
                system_prompt=child_system_prompt,
                max_iterations=child_agent.max_iterations if child_agent.max_iterations is not None else settings.agent.child_max_iterations,
                trust_level=await resolve_trust_level(db, UUID(user_id)),
                delegation=child_delegation,
                event_queue=event_queue,
                workspace_id=workspace_id,
                workspace_slug=workspace_slug,
                allowed_tools={t.name for t in child_tools_list},
            )

            child_loop.execution_agent_id = child_uuid
            # Return the connection to the pool while the model and tools run.
            await db.commit()

            # 5. Execute child agent
            user_input = task
            if context:
                user_input = f"## Task\n{task}\n\n## Context\n{context}"

            # Switch current_agent_id to the child so tool handlers
            # (e.g. knowledge_retrieval) resolve the child's config, not the parent's.
            parent_agent_id_token = current_agent_id.set(str(child_uuid))

            finished = False
            try:
                async with (
                    asyncio.timeout(settings.agent.delegation_timeout),
                    aclosing(child_loop.run(
                        user_input=user_input,
                        user_id=UUID(user_id),
                        session_id=UUID(session_id),  # Share parent's sandbox
                        conversation_history=[],  # Child has no history
                        tools=child_tools_schema,
                    )) as events,
                ):
                    async for event in events:
                        if isinstance(event, str):
                            # Proxy child events to parent's SSE stream
                            if event_queue:
                                await _proxy_child_event(event_queue, delegation_id, event)
                        elif isinstance(event, AgentStep):
                            if event.done:
                                final_output = event.final_output
                                finished = True
            finally:
                current_agent_id.reset(parent_agent_id_token)

            if not finished or child_loop.stop_reason == "max_iterations":
                raise RuntimeError("子智能体未完成任务或达到迭代上限")
            return final_output
        except TimeoutError as exc:
            status = "timeout"
            error = f"Error: delegation timed out after {settings.agent.delegation_timeout}s"
            raise TimeoutError(error) from exc
        except asyncio.CancelledError:
            status, error = "failed", "委派执行已取消"
            raise
        except Exception as exc:
            status, error = "failed", str(exc)
            logger.exception("delegation_failed", delegation_id=str(delegation_id))
            raise
        finally:
            # Preparation failures can leave a rolled-back transaction pending.
            await db.rollback()
            duration = int((time.monotonic() - t_start) * 1000)
            await db.execute(
                update(Delegation)
                .where(Delegation.id == delegation_id, Delegation.user_id == UUID(user_id))
                .values(status=status, result=final_output if status == "completed" else None,
                        error=error, duration_ms=duration, completed_at=datetime.now(UTC))
            )
            await db.commit()
            if event_queue:
                await event_queue.put({
                    "type": "delegation_end", "delegation_id": str(delegation_id), "status": status,
                    "result_preview": final_output[:500], "error": error, "duration_ms": duration,
                })


async def _load_child_agent(
    db: AsyncSession, child_id: UUID, parent_id: UUID, user_id: UUID, tenant_id: UUID | None = None,
    *, published_child_ids: tuple[UUID, ...] | None = None,
) -> Agent | None:
    """Resolve the binding from the running version, then apply live visibility."""
    if published_child_ids is not None:
        if child_id not in published_child_ids:
            return None
    else:
        rel_result = await db.execute(
            select(AgentRelationship).where(
                AgentRelationship.parent_id == parent_id, AgentRelationship.child_id == child_id,
            )
        )
        if not rel_result.scalar_one_or_none():
            return None

    from agent_platform.core.chat import load_agent

    tenant_id = tenant_id or execution_tenant_id(user_id)
    if tenant_id is None:
        return None
    user = await require_execution_user(db, user_id, tenant_id)
    return await load_agent(db, child_id, user=user, tenant_id=tenant_id)



def _build_child_tools(
    tool_executor: ToolExecutor,
    child_agent: Agent | DynamicSubAgent,
    current_depth: int,
    max_depth: int,
    *,
    parent_allowed_tools: set[str] | None,
) -> tuple[list, list]:
    """Build tool list for child agent with depth-aware filtering."""
    from agent_platform.tools.executor import visible_registry_tools

    all_tools = visible_registry_tools(
        tool_executor, getattr(child_agent, "tenant_id", None),
        include_remote=bool(child_agent and child_agent.enabled_tools),
    )

    # Filter by child's enabled_tools.
    # knowledge_retrieval and delegate_task are auto-injected based on
    # bindings, not manual tool selection — exclude them from the filter.
    # ui_* frontend tools are HARD-excluded regardless of enabled_tools:
    # child agents share the parent's session and must never drive the
    # user's browser directly.
    if child_agent.enabled_tools:
        enabled_set = set(child_agent.enabled_tools)
        filtered = [
            t for t in all_tools
            if t.name in enabled_set
            and t.name != "knowledge_retrieval"
            and t.name != "delegate_task"
            and t.execution_location != "frontend"
        ]
    else:
        filtered = [
            t for t in all_tools
            if t.name != "knowledge_retrieval"
            and t.name != "delegate_task"
            and t.execution_location != "frontend"
        ]

    # Auto-inject knowledge_retrieval if child has knowledge bases bound
    has_knowledge = bool(child_agent.knowledge_bases)
    if has_knowledge:
        kr_tool = next((t for t in all_tools if t.name == "knowledge_retrieval"), None)
        if kr_tool:
            filtered.append(kr_tool)

    # Auto-inject delegate_task so the child can delegate to its own children
    # OR dynamically spawn temp agents (nested delegation), within the depth limit.
    if current_depth < max_depth:
        dt_tool = next((t for t in all_tools if t.name == "delegate_task"), None)
        if dt_tool:
            filtered.append(dt_tool)

    # Dynamic and configured descendants may only narrow the parent grant.
    # None means the caller did not supply authorization; an empty set denies all.
    filtered = [tool for tool in filtered if tool.name in (parent_allowed_tools or set())]

    # Build OpenAI schema
    tools_schema = []
    for t in filtered:
        tools_schema.append({
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            },
        })

    return filtered, tools_schema


async def _build_child_system_prompt(
    db: AsyncSession,
    user_id: UUID,
    task: str,
    tools_list: list,
    child_agent: Agent | DynamicSubAgent,
) -> str:
    """Build system prompt for child agent with inheritance."""
    # Get memory context
    memory_data = await MemoryService.get_memories_for_prompt(
        db, user_id, task, top_k=settings.agent.memory_top_k, agent_id=child_agent.id
    )

    matched_skills = await SkillService.get_skills_for_prompt(
        db, user_id, task, top_k=3, tenant_id=child_agent.tenant_id, bound_skills=child_agent.skills
    )

    # Build child agent info section
    child_info = f"\n## Your Role\nYou are **{child_agent.name}**, a specialized sub-agent."
    if child_agent.description:
        child_info += f"\n{child_agent.description}"

    # Load user portrait
    from agent_platform.db import UserProfile
    tenant_id = child_agent.tenant_id
    result = await db.execute(
        select(UserProfile).where(
            UserProfile.user_id == user_id,
            UserProfile.tenant_id == tenant_id,
        )
    )
    user_profile = result.scalar_one_or_none()
    user_portrait = user_profile.personal_portrait if user_profile else None

    return build_system_prompt(
        tools=tools_list,
        persistent_memories=memory_data["l1_memories"],
        relevant_memories=memory_data["l2_memories"] + memory_data["l3_memories"],
        daily_memories=memory_data["daily_memories"],
        relevant_skills=matched_skills if matched_skills else None,
        agent_prompt=child_agent.system_prompt,
        child_agents=child_agent.children if child_agent.children else None,
        user_portrait=user_portrait,
    ) + child_info


async def _build_child_provider(db: AsyncSession, child_agent: Agent | DynamicSubAgent):
    """Build a child provider with the common execution settings and tenant policy."""
    try:
        return await build_agent_provider(
            db, tenant_id=child_agent.tenant_id,
            config=AgentRuntimeConfig.from_agent(child_agent),
        )
    except ModelUnavailableError:
        return None


async def _proxy_child_event(
    event_queue: asyncio.Queue,
    delegation_id: UUID,
    event: AgentEvent | str,
) -> None:
    """Proxy the common execution payload with the parent's delegation identity."""
    decoded = decode_agent_event(event)
    payload = event_payload(decoded) if decoded is not None else None
    if payload is None or payload["type"] not in {"thinking", "text_delta", "tool_call", "tool_result"}:
        return
    await event_queue.put({
        **payload,
        "type": f"delegation_{payload['type']}",
        "delegation_id": str(delegation_id),
    })


# Handler registry
DELEGATION_HANDLERS: dict[str, Callable] = {
    "delegate_task": handle_delegate_task,
}
