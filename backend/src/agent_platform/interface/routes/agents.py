"""Agent management routes — admin CRUD + user read-only + multi-agent hierarchy."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload, with_loader_criteria

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.auth.permissions import (
    can_manage,
    check_creation,
    is_tenant_admin,
    require_management,
    require_operational,
    visible_filter,
)
from agent_platform.db.connection import get_db
from agent_platform.db.models import (
    Agent,
    AgentGraphKnowledgeBase,
    AgentKnowledgeBase,
    AgentRelationship,
    AgentSkill,
    GraphKnowledgeBase,
    KnowledgeBase,
    LLMModel,
    MCPServer,
    RemoteTool,
    Skill,
)
from agent_platform.llm.catalog import available_model_filter

router = APIRouter(tags=["agents"])


# ---- Schemas ----


class AgentBrief(BaseModel):
    """Brief agent info for hierarchy display."""
    id: UUID
    name: str
    description: str | None = None
    icon: str = "robot"
    is_active: bool = True

    model_config = {"from_attributes": True}


class AgentOut(BaseModel):
    id: UUID
    name: str
    description: str | None = None
    icon: str = "robot"
    system_prompt: str | None = None
    model_id: UUID | None = None
    model_name: str | None = None
    enabled_tools: list[str] = []
    cloud_browser_enabled: bool = False
    mcp_server_ids: list[str] = []
    mcp_all_tools_server_ids: list[str] = []
    temperature: float | None = None
    max_iterations: int | None = None
    welcome_message: str | None = None
    starter_prompts: list[dict] | None = None
    enable_memory_extraction: bool = True
    enable_retry: bool = True
    enable_auto_title: bool = True
    is_active: bool = True
    skill_ids: list[str] = []
    knowledge_base_ids: list[str] = []
    graph_knowledge_base_ids: list[str] = []
    # Multi-agent fields
    parent_ids: list[str] = []
    child_ids: list[str] = []
    children_count: int = 0
    tenant_id: UUID | None = None
    created_by: UUID | None = None
    visibility: str = "tenant"
    can_edit: bool = False
    tenant_owned: bool = False

    model_config = {"from_attributes": True}


class AgentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str | None = None
    icon: str = Field(default="robot", max_length=64)
    system_prompt: str | None = None
    model_id: UUID | None = None
    enabled_tools: list[str] = Field(default_factory=list)
    mcp_server_ids: list[str] = Field(default_factory=list)
    mcp_all_tools_server_ids: list[str] = Field(default_factory=list)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_iterations: int | None = Field(default=None, ge=1, le=500)
    welcome_message: str | None = None
    starter_prompts: list[dict] | None = None
    enable_memory_extraction: bool = True
    enable_retry: bool = True
    enable_auto_title: bool = True
    skill_ids: list[str] = Field(default_factory=list)
    knowledge_base_ids: list[str] = Field(default_factory=list)
    graph_knowledge_base_ids: list[str] = Field(default_factory=list)
    child_ids: list[str] = Field(default_factory=list)
    tenant_owned: bool = False
    visibility: str = Field(default="private", pattern="^(tenant|private)$")


class AgentUpdate(BaseModel):
    name: str | SkipJsonSchema[None] = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    icon: str | SkipJsonSchema[None] = Field(default=None, max_length=64)
    system_prompt: str | None = None
    model_id: UUID | None = None
    enabled_tools: list[str] | None = None
    mcp_server_ids: list[str] | None = None
    mcp_all_tools_server_ids: list[str] | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_iterations: int | None = Field(default=None, ge=1, le=500)
    welcome_message: str | None = None
    starter_prompts: list[dict] | None = None
    enable_memory_extraction: bool | SkipJsonSchema[None] = None
    enable_retry: bool | SkipJsonSchema[None] = None
    enable_auto_title: bool | SkipJsonSchema[None] = None
    skill_ids: list[str] | None = None
    knowledge_base_ids: list[str] | None = None
    graph_knowledge_base_ids: list[str] | None = None
    is_active: bool | SkipJsonSchema[None] = None
    child_ids: list[str] | None = None
    visibility: str | SkipJsonSchema[None] = Field(default=None, pattern="^(tenant|private)$")

    @field_validator("name", "icon", "enable_memory_extraction", "enable_retry",
                     "enable_auto_title", "is_active", "visibility", mode="before")
    @classmethod
    def reject_explicit_null(cls, value):
        if value is None:
            raise ValueError("字段不能为 null；不修改时请省略该字段")
        return value

    def is_set(self, field_name: str) -> bool:
        """Check if a field was explicitly provided in the request (even if null)."""
        return field_name in self.model_fields_set


# ---- Admin CRUD ----


@router.get("/api/admin/agents", response_model=list[AgentOut])
async def admin_list_agents(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    result = await db.execute(
        select(Agent)
        .options(
            joinedload(Agent.model),
            selectinload(Agent.skills),
            selectinload(Agent.knowledge_bases),
            selectinload(Agent.graph_knowledge_bases),
            selectinload(Agent.children),
            selectinload(Agent.parents),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(_agent_visible_to(user))
        .order_by(Agent.created_at)
    )
    agents = result.scalars().all()
    admin = await is_tenant_admin(db, user.id, user.tenant_id) if any(a.tenant_owned for a in agents) else False
    return [_agent_to_dict(a, user=user, admin=admin) for a in agents]


@router.post("/api/admin/agents", response_model=AgentOut)
async def admin_create_agent(
    req: AgentCreate,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    await check_creation(db, user, req.tenant_owned, req.visibility)
    if req.model_id:
        result = await db.execute(
            select(LLMModel).where(LLMModel.id == req.model_id, available_model_filter(user.tenant_id))
        )
        if not result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="模型不存在")

    agent = Agent(
        name=req.name,
        description=req.description,
        icon=req.icon,
        system_prompt=req.system_prompt,
        model_id=req.model_id,
        enabled_tools=req.enabled_tools,
        mcp_server_ids=req.mcp_server_ids,
        mcp_all_tools_server_ids=req.mcp_all_tools_server_ids,
        temperature=req.temperature,
        max_iterations=req.max_iterations,
        welcome_message=req.welcome_message,
        starter_prompts=req.starter_prompts,
        enable_memory_extraction=req.enable_memory_extraction,
        enable_retry=req.enable_retry,
        enable_auto_title=req.enable_auto_title,
        created_by=user.id,
        tenant_id=user.tenant_id,
        visibility=req.visibility,
        tenant_owned=req.tenant_owned,
    )
    db.add(agent)
    await db.flush()

    # Validate MCP server bindings belong to the same tenant
    await _validate_remote_tools(db, user, req.enabled_tools)
    if req.mcp_server_ids:
        await _validate_mcp_servers(db, user, req.mcp_server_ids)
    if req.mcp_all_tools_server_ids:
        await _validate_mcp_servers(db, user, req.mcp_all_tools_server_ids)
        if not set(req.mcp_all_tools_server_ids).issubset(req.mcp_server_ids):
            raise HTTPException(status_code=422, detail="全选 MCP 服务必须已绑定到智能体")

    # Bind skills
    if req.skill_ids:
        await _validate_skills(db, user, req.skill_ids)
        for sid in req.skill_ids:
            skill_uuid = UUID(sid) if isinstance(sid, str) else sid
            db.add(AgentSkill(agent_id=agent.id, skill_id=skill_uuid))

    # Bind knowledge bases
    if req.knowledge_base_ids:
        await _validate_knowledge_bases(db, user, req.knowledge_base_ids)
        for kb_id in req.knowledge_base_ids:
            kb_uuid = UUID(kb_id) if isinstance(kb_id, str) else kb_id
            db.add(AgentKnowledgeBase(agent_id=agent.id, knowledge_base_id=kb_uuid))

    # Bind graph knowledge bases
    if req.graph_knowledge_base_ids:
        await _validate_graph_knowledge_bases(db, user, req.graph_knowledge_base_ids)
        for kb_id in req.graph_knowledge_base_ids:
            kb_uuid = UUID(kb_id) if isinstance(kb_id, str) else kb_id
            db.add(AgentGraphKnowledgeBase(agent_id=agent.id, knowledge_base_id=kb_uuid))

    # Bind child relationships
    if req.child_ids:
        await _set_child_relationships(db, agent.id, req.child_ids, user)

    await db.flush()

    # Reload with relationships
    result = await db.execute(
        select(Agent)
        .options(
            joinedload(Agent.model),
            selectinload(Agent.skills),
            selectinload(Agent.knowledge_bases),
            selectinload(Agent.graph_knowledge_bases),
            selectinload(Agent.children),
            selectinload(Agent.parents),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(Agent.id == agent.id)
    )
    agent = result.scalar_one()
    return _agent_to_dict(agent, user=user, admin=bool(agent.tenant_owned))


@router.put("/api/admin/agents/{agent_id}", response_model=AgentOut)
async def admin_update_agent(
    agent_id: UUID,
    req: AgentUpdate,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    result = await db.execute(
        select(Agent)
        .options(
            joinedload(Agent.model),
            selectinload(Agent.skills),
            selectinload(Agent.knowledge_bases),
            selectinload(Agent.graph_knowledge_bases),
            selectinload(Agent.children),
            selectinload(Agent.parents),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(Agent.id == agent_id, Agent.tenant_id == user.tenant_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="智能体不存在")
    await require_management(db, agent, user)

    require_operational(agent)
    if req.is_set("name"):
        agent.name = req.name
    if req.is_set("description"):
        agent.description = req.description
    if req.is_set("icon"):
        agent.icon = req.icon
    if req.is_set("system_prompt"):
        agent.system_prompt = req.system_prompt
    if req.is_set("model_id"):
        if req.model_id is not None:
            model_result = await db.execute(
                select(LLMModel).where(LLMModel.id == req.model_id, available_model_filter(user.tenant_id))
            )
            if not model_result.scalar_one_or_none():
                raise HTTPException(status_code=404, detail="模型不存在")
        agent.model_id = req.model_id
    if req.is_set("enabled_tools"):
        await _validate_remote_tools(db, user, req.enabled_tools or [])
        agent.enabled_tools = req.enabled_tools if req.enabled_tools is not None else []
    if req.is_set("mcp_server_ids"):
        if req.mcp_server_ids:
            await _validate_mcp_servers(db, user, req.mcp_server_ids)
        agent.mcp_server_ids = req.mcp_server_ids if req.mcp_server_ids is not None else []
        if not req.is_set("mcp_all_tools_server_ids"):
            bound_ids = set(agent.mcp_server_ids)
            agent.mcp_all_tools_server_ids = [
                server_id
                for server_id in (agent.mcp_all_tools_server_ids or [])
                if server_id in bound_ids
            ]
    if req.is_set("mcp_all_tools_server_ids"):
        all_tools_server_ids = req.mcp_all_tools_server_ids or []
        if all_tools_server_ids:
            await _validate_mcp_servers(db, user, all_tools_server_ids)
        if not set(all_tools_server_ids).issubset(agent.mcp_server_ids or []):
            raise HTTPException(status_code=422, detail="全选 MCP 服务必须已绑定到智能体")
        agent.mcp_all_tools_server_ids = all_tools_server_ids
    if req.is_set("temperature"):
        agent.temperature = req.temperature
    if req.is_set("max_iterations"):
        agent.max_iterations = req.max_iterations
    if req.is_set("welcome_message"):
        agent.welcome_message = req.welcome_message
    if req.is_set("starter_prompts"):
        agent.starter_prompts = req.starter_prompts
    if req.is_set("enable_memory_extraction"):
        agent.enable_memory_extraction = req.enable_memory_extraction
    if req.is_set("enable_retry"):
        agent.enable_retry = req.enable_retry
    if req.is_set("enable_auto_title"):
        agent.enable_auto_title = req.enable_auto_title
    if req.is_set("is_active"):
        agent.is_active = req.is_active
    if req.is_set("visibility"):
        await check_creation(db, user, agent.tenant_owned, req.visibility)
        agent.visibility = req.visibility

    # Update skill bindings if provided
    if req.is_set("skill_ids"):
        await db.execute(
            AgentSkill.__table__.delete().where(
                AgentSkill.__table__.c.agent_id == agent_id
            )
        )
        if req.skill_ids:
            await _validate_skills(db, user, req.skill_ids)
            for sid in req.skill_ids:
                skill_uuid = UUID(sid) if isinstance(sid, str) else sid
                db.add(AgentSkill(agent_id=agent_id, skill_id=skill_uuid))

    # Update knowledge base bindings if provided
    if req.is_set("knowledge_base_ids"):
        await db.execute(
            AgentKnowledgeBase.__table__.delete().where(
                AgentKnowledgeBase.__table__.c.agent_id == agent_id
            )
        )
        if req.knowledge_base_ids:
            await _validate_knowledge_bases(db, user, req.knowledge_base_ids)
            for kb_id in req.knowledge_base_ids:
                kb_uuid = UUID(kb_id) if isinstance(kb_id, str) else kb_id
                db.add(AgentKnowledgeBase(agent_id=agent_id, knowledge_base_id=kb_uuid))

    # Update graph knowledge base bindings if provided
    if req.is_set("graph_knowledge_base_ids"):
        await db.execute(
            AgentGraphKnowledgeBase.__table__.delete().where(
                AgentGraphKnowledgeBase.__table__.c.agent_id == agent_id
            )
        )
        if req.graph_knowledge_base_ids:
            await _validate_graph_knowledge_bases(db, user, req.graph_knowledge_base_ids)
            for kb_id in req.graph_knowledge_base_ids:
                kb_uuid = UUID(kb_id) if isinstance(kb_id, str) else kb_id
                db.add(AgentGraphKnowledgeBase(agent_id=agent_id, knowledge_base_id=kb_uuid))

    # Update child relationships if provided
    if req.is_set("child_ids"):
        await _set_child_relationships(db, agent_id, req.child_ids or [], user)

    await db.flush()

    # FK and association-table writes do not update already-loaded relationships.
    # Refresh them so the response describes the persisted configuration.
    result = await db.execute(
        select(Agent)
        .options(
            joinedload(Agent.model),
            selectinload(Agent.skills),
            selectinload(Agent.knowledge_bases),
            selectinload(Agent.graph_knowledge_bases),
            selectinload(Agent.children),
            selectinload(Agent.parents),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(Agent.id == agent_id)
        .execution_options(populate_existing=True)
    )
    agent = result.scalar_one()
    return _agent_to_dict(agent, user=user, admin=bool(agent.tenant_owned))


@router.delete("/api/admin/agents/{agent_id}")
async def admin_delete_agent(
    agent_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.tenant_id == user.tenant_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="智能体不存在")
    await require_management(db, agent, user)

    # Clean up relationships (both directions)
    await db.execute(
        delete(AgentRelationship).where(
            (AgentRelationship.parent_id == agent_id)
            | (AgentRelationship.child_id == agent_id)
        )
    )

    # Clean up skill bindings
    await db.execute(
        AgentSkill.__table__.delete().where(
            AgentSkill.__table__.c.agent_id == agent_id
        )
    )

    # Clean up knowledge base bindings
    await db.execute(
        AgentKnowledgeBase.__table__.delete().where(
            AgentKnowledgeBase.__table__.c.agent_id == agent_id
        )
    )

    # Clean up graph knowledge base bindings
    await db.execute(
        AgentGraphKnowledgeBase.__table__.delete().where(
            AgentGraphKnowledgeBase.__table__.c.agent_id == agent_id
        )
    )

    await db.delete(agent)
    await db.flush()
    return {"message": "智能体已删除"}


# ---- User read-only ----


@router.get("/api/agents", response_model=list[AgentOut])
async def list_agents(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    result = await db.execute(
        select(Agent)
        .options(
            joinedload(Agent.model),
            selectinload(Agent.skills),
            selectinload(Agent.knowledge_bases),
            selectinload(Agent.graph_knowledge_bases),
            selectinload(Agent.children),
            selectinload(Agent.parents),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(Agent.is_active, _agent_visible_to(user))
        .order_by(Agent.created_at)
    )
    agents = result.scalars().all()
    admin = await is_tenant_admin(db, user.id, user.tenant_id) if any(a.tenant_owned for a in agents) else False
    return [_agent_to_dict(a, include_prompt=False, user=user, admin=admin) for a in agents]


@router.get("/api/agents/{agent_id}", response_model=AgentOut)
async def get_agent(
    agent_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    result = await db.execute(
        select(Agent)
        .options(
            joinedload(Agent.model),
            selectinload(Agent.skills),
            selectinload(Agent.knowledge_bases),
            selectinload(Agent.graph_knowledge_bases),
            selectinload(Agent.children),
            selectinload(Agent.parents),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(Agent.id == agent_id, Agent.is_active, _agent_visible_to(user))
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="智能体不存在")

    admin = agent.tenant_owned and await is_tenant_admin(db, user.id, user.tenant_id)
    return _agent_to_dict(agent, include_prompt=False, user=user, admin=admin)


@router.get("/api/agents/{agent_id}/stats")
async def get_agent_stats(
    agent_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Get usage statistics for an agent (current user's sessions only)."""
    from agent_platform.db.models import Message, Session

    visible = await db.scalar(
        select(func.count()).select_from(Agent).where(
            Agent.id == agent_id, _agent_visible_to(user)
        )
    )
    if not visible:
        raise HTTPException(status_code=404, detail="智能体不存在")

    # Total sessions for this agent owned by current user
    sessions_result = await db.execute(
        select(Session).where(
            Session.agent_id == agent_id,
            Session.user_id == user.id,
        )
    )
    sessions = sessions_result.scalars().all()
    session_ids = [s.id for s in sessions]
    total_sessions = len(sessions)

    # Last active time
    last_active_at = None
    if sessions:
        last_session = max(sessions, key=lambda s: s.updated_at)
        last_active_at = last_session.updated_at.isoformat()

    # Total messages across all sessions
    total_messages = 0
    if session_ids:
        msg_count_result = await db.execute(
            select(func.count()).select_from(Message).where(
                Message.session_id.in_(session_ids)
            )
        )
        total_messages = msg_count_result.scalar() or 0

    return {
        "total_sessions": total_sessions,
        "total_messages": total_messages,
        "last_active_at": last_active_at,
    }


# ---- Hierarchy endpoints ----


@router.get("/api/agents/{agent_id}/children", response_model=list[AgentBrief])
async def get_agent_children(
    agent_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    """Get all direct children of an agent."""
    result = await db.execute(
        select(Agent)
        .join(
            AgentRelationship,
            AgentRelationship.child_id == Agent.id,
        )
        .where(
            AgentRelationship.parent_id == agent_id,
            Agent.is_active,
            _agent_visible_to(user),
        )
        .order_by(Agent.created_at)
    )
    children = result.scalars().all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "description": c.description,
            "icon": c.icon,
            "is_active": c.is_active,
        }
        for c in children
    ]


@router.get("/api/agents/{agent_id}/tree")
async def get_agent_tree(
    agent_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Get the full hierarchy tree rooted at the specified agent."""
    result = await db.execute(
        select(Agent)
        .options(
            selectinload(Agent.children),
            with_loader_criteria(Agent, _agent_visible_to(user), include_aliases=True),
        )
        .where(Agent.id == agent_id, _agent_visible_to(user))
    )
    root = result.scalar_one_or_none()
    if not root:
        raise HTTPException(status_code=404, detail="智能体不存在")

    return _build_tree(root, visited=set())


# ---- Helpers ----


async def _set_child_relationships(
    db: AsyncSession, parent_id: UUID, child_ids: list[str], user
) -> None:
    """Set child relationships for a parent agent (replaces existing)."""
    # Remove existing child relationships for this parent
    await db.execute(
        delete(AgentRelationship).where(AgentRelationship.parent_id == parent_id)
    )

    if not child_ids:
        return

    # Validate all child IDs exist
    child_uuids = []
    for cid in child_ids:
        child_uuid = UUID(cid) if isinstance(cid, str) else cid
        child_uuids.append(child_uuid)

    result = await db.execute(
        select(Agent.id).where(Agent.id.in_(child_uuids), _agent_visible_to(user))
    )
    existing_ids = set(result.scalars().all())

    missing = set(child_uuids) - existing_ids
    if missing:
        raise HTTPException(
            status_code=404,
            detail=f"子智能体不存在: {', '.join(str(m) for m in missing)}",
        )

    # Self-reference check
    if parent_id in child_uuids:
        raise HTTPException(status_code=400, detail="不能将智能体设为自己的子级")

    # Cycle detection: check if any child is an ancestor of parent
    for child_uuid in child_uuids:
        if await _would_create_cycle(db, parent_id, child_uuid):
            raise HTTPException(
                status_code=400,
                detail="不能形成循环的智能体层级关系",
            )

    # Create new relationships
    for child_uuid in child_uuids:
        db.add(AgentRelationship(parent_id=parent_id, child_id=child_uuid))


async def _would_create_cycle(
    db: AsyncSession, parent_id: UUID, child_id: UUID
) -> bool:
    """Check if adding parent->child would create a cycle.

    A cycle exists if child_id is an ancestor of parent_id
    (i.e., parent is already a descendant of child).
    """
    # BFS from parent_id upward through its ancestors
    visited = set()
    queue = [parent_id]

    while queue:
        current = queue.pop(0)
        if current == child_id:
            return True
        if current in visited:
            continue
        visited.add(current)

        # Get parents of current node
        result = await db.execute(
            select(AgentRelationship.parent_id).where(
                AgentRelationship.child_id == current
            )
        )
        parents = result.scalars().all()
        queue.extend(parents)

    return False


def _build_tree(agent: Agent, visited: set) -> dict:
    """Recursively build a hierarchy tree dict."""
    node = {
        "id": str(agent.id),
        "name": agent.name,
        "description": agent.description,
        "icon": agent.icon,
        "is_active": agent.is_active,
        "children": [],
    }

    if agent.id in visited:
        return node  # Prevent infinite recursion on DAG cycles

    visited.add(agent.id)

    if agent.children:
        for child in agent.children:
            node["children"].append(_build_tree(child, visited))

    return node


def _agent_visible_to(user):
    return (
        (Agent.tenant_id == user.tenant_id)
        & or_(Agent.visibility == "tenant", Agent.created_by == user.id)
    )


async def _validate_knowledge_bases(
    db: AsyncSession, user, knowledge_base_ids: list[str]
) -> None:
    ids = [UUID(value) if isinstance(value, str) else value for value in knowledge_base_ids]
    if not ids:
        return
    result = await db.execute(
        select(KnowledgeBase.id).where(
            KnowledgeBase.id.in_(ids),
            KnowledgeBase.tenant_id == user.tenant_id,
            or_(KnowledgeBase.visibility == "tenant", KnowledgeBase.created_by == user.id),
        )
    )
    if set(result.scalars().all()) != set(ids):
        raise HTTPException(status_code=404, detail="知识库不存在或无权访问")


async def _validate_graph_knowledge_bases(
    db: AsyncSession, user, graph_knowledge_base_ids: list[str]
) -> None:
    ids = [UUID(value) if isinstance(value, str) else value for value in graph_knowledge_base_ids]
    if not ids:
        return
    result = await db.execute(
        select(GraphKnowledgeBase.id).where(
            GraphKnowledgeBase.id.in_(ids),
            GraphKnowledgeBase.tenant_id == user.tenant_id,
            or_(
                GraphKnowledgeBase.visibility == "tenant",
                GraphKnowledgeBase.created_by == user.id,
            ),
        )
    )
    if set(result.scalars().all()) != set(ids):
        raise HTTPException(status_code=404, detail="图谱知识库不存在或无权访问")


async def _validate_skills(db, user, skill_ids) -> None:
    from agent_platform.db.models import Skill
    from agent_platform.skills.service import skill_filter

    ids = {UUID(str(value)) for value in skill_ids}
    allowed = await db.scalars(select(Skill.id).where(
        Skill.id.in_(ids), Skill.is_active, skill_filter(user.id, user.tenant_id, shared=True)))
    if set(allowed) != ids:
        raise HTTPException(404, "技能不存在或无权使用")


async def _validate_remote_tools(db, user, names, *, publishing=False, shared=False) -> None:
    if not names:
        return
    tools = (await db.scalars(select(RemoteTool).where(RemoteTool.name.in_(names)))).all()
    allowed = visible_filter(RemoteTool, user.id, user.tenant_id)
    if publishing:
        allowed &= RemoteTool.is_active
    if shared:
        allowed &= RemoteTool.visibility == "tenant"
    if tools:
        valid = set(await db.scalars(select(RemoteTool.name).where(RemoteTool.name.in_(names), allowed)))
        if any(tool.name not in valid for tool in tools):
            raise HTTPException(422, "远程工具不存在、不可用或不可共享")
    # An absent namespaced function must not silently become a grant after deletion.
    import re

    if any(re.match(r"^r[0-9a-f]{12}_", name) and name not in {t.name for t in tools} for name in names):
        raise HTTPException(422, "远程工具已删除或改名，请重新选择")


async def validate_publication(db: AsyncSession, user, agent: Agent) -> None:
    """Check stored link rows before projecting a version via filtered relationships."""
    from agent_platform.skills.service import skill_filter

    shared = agent.visibility == "tenant"
    for link, source, target, resource in (
        (AgentKnowledgeBase, AgentKnowledgeBase.agent_id, AgentKnowledgeBase.knowledge_base_id, KnowledgeBase),
        (AgentGraphKnowledgeBase, AgentGraphKnowledgeBase.agent_id, AgentGraphKnowledgeBase.knowledge_base_id, GraphKnowledgeBase),
        (AgentRelationship, AgentRelationship.parent_id, AgentRelationship.child_id, Agent),
        (AgentSkill, AgentSkill.agent_id, AgentSkill.skill_id, Skill),
    ):
        bound = set(await db.scalars(select(target).select_from(link).where(source == agent.id)))
        if not bound:
            continue
        if resource is Skill:
            allowed = skill_filter(user.id, agent.tenant_id, shared=True)
            if shared:
                allowed &= Skill.is_public
        else:
            allowed = visible_filter(resource, user.id, agent.tenant_id)
            if shared:
                allowed &= resource.visibility == "tenant"
        visible = await db.scalars(select(resource.id).where(resource.id.in_(bound), resource.is_active, allowed))
        if set(visible) != bound:
            raise HTTPException(422, "关联资源不可用或共享范围不足，请检查技能、知识库及子智能体")
    try:
        servers = {UUID(str(item)) for item in agent.mcp_server_ids or []}
        all_tools = {UUID(str(item)) for item in agent.mcp_all_tools_server_ids or []}
    except ValueError as error:
        raise HTTPException(422, "MCP 服务绑定无效") from error
    if not all_tools.issubset(servers):
        raise HTTPException(422, "请重新选择 MCP 服务")
    if servers:
        allowed = visible_filter(MCPServer, user.id, agent.tenant_id)
        if shared:
            allowed &= MCPServer.visibility == "tenant"
        valid = await db.scalars(select(MCPServer.id).where(MCPServer.id.in_(servers), MCPServer.is_active, allowed))
        if set(valid) != servers:
            raise HTTPException(422, "MCP 服务不可用或未共享")
    await _validate_remote_tools(db, user, agent.enabled_tools, publishing=True, shared=shared)


async def _validate_mcp_servers(db: AsyncSession, user, mcp_server_ids: list[str]) -> None:
    ids = [UUID(value) if isinstance(value, str) else value for value in mcp_server_ids]
    if not ids:
        return
    result = await db.execute(
        select(MCPServer.id).where(
            MCPServer.id.in_(ids),
            visible_filter(MCPServer, user.id, user.tenant_id),
        )
    )
    if set(result.scalars().all()) != set(ids):
        raise HTTPException(status_code=404, detail="MCP Server 不存在或无权访问")


def _agent_to_dict(agent: Agent, include_prompt: bool = True, user=None, admin: bool = False) -> dict:
    from agent_platform.cloud_browser.runtime import get_runtime

    d = {
        "id": agent.id,
        "name": agent.name,
        "description": agent.description,
        "icon": agent.icon,
        "model_id": agent.model_id,
        "model_name": agent.model.name if agent.model else None,
        "enabled_tools": agent.enabled_tools or [],
        "cloud_browser_enabled": get_runtime().enabled and "cloud_browser_open" in (agent.enabled_tools or []),
        "mcp_server_ids": agent.mcp_server_ids or [],
        "mcp_all_tools_server_ids": agent.mcp_all_tools_server_ids or [],
        "temperature": agent.temperature,
        "max_iterations": agent.max_iterations,
        "welcome_message": agent.welcome_message,
        "starter_prompts": agent.starter_prompts,
        "enable_memory_extraction": agent.enable_memory_extraction,
        "enable_retry": agent.enable_retry if agent.enable_retry is not None else True,
        "enable_auto_title": agent.enable_auto_title if agent.enable_auto_title is not None else True,
        "is_active": agent.is_active,
        "skill_ids": [str(s.id) for s in agent.skills] if agent.skills else [],
        "knowledge_base_ids": [str(kb.id) for kb in agent.knowledge_bases] if agent.knowledge_bases else [],
        "graph_knowledge_base_ids": [str(kb.id) for kb in agent.graph_knowledge_bases] if agent.graph_knowledge_bases else [],
        "parent_ids": [str(p.id) for p in agent.parents] if agent.parents else [],
        "child_ids": [str(c.id) for c in agent.children] if agent.children else [],
        "children_count": len(agent.children) if agent.children else 0,
        "tenant_id": agent.tenant_id,
        "created_by": agent.created_by,
        "visibility": agent.visibility or "tenant",
        "tenant_owned": bool(getattr(agent, "tenant_owned", False)),
        "can_edit": bool(user and can_manage(agent, user.id, user.tenant_id, admin)),
    }
    if not d["can_edit"]:
        for key in ("mcp_server_ids", "mcp_all_tools_server_ids", "enabled_tools",
                    "knowledge_base_ids", "graph_knowledge_base_ids", "skill_ids"):
            d[key] = []
    if include_prompt and d["can_edit"]:
        d["system_prompt"] = agent.system_prompt
    return d
