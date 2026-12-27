"""Portal routes — 用户端对话门户的精简只读接口。

与 /api/agents 的区别：只返回门户展示所需字段（名称/描述/图标/欢迎语/快捷提问），
不暴露 system_prompt、工具配置、模型等实现细节。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.cloud_browser.runtime import get_runtime
from agent_platform.db.connection import get_db
from agent_platform.db.models import Agent, User

router = APIRouter(tags=["portal"])


class PortalAgentOut(BaseModel):
    """门户可见的 agent 精简信息（脱敏）。"""

    id: UUID
    name: str
    description: str | None = None
    icon: str = "robot"
    welcome_message: str | None = None
    starter_prompts: list[dict] | None = None
    local_browser_enabled: bool = False
    cloud_browser_enabled: bool = False


def _portal_agents(user: User):
    # Keep prompts and execution configuration out of the portal's DB result.
    return select(Agent).options(
        load_only(
            Agent.id, Agent.name, Agent.description, Agent.icon, Agent.welcome_message,
            Agent.starter_prompts, Agent.enabled_tools, raiseload=True,
        )
    ).where(
        Agent.is_active, Agent.tenant_id == user.tenant_id,
        or_(Agent.visibility == "tenant", Agent.created_by == user.id),
    )


def _to_portal_out(agent: Agent, *, cloud_enabled: bool) -> PortalAgentOut:
    return PortalAgentOut(
        id=agent.id,
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        welcome_message=agent.welcome_message,
        starter_prompts=agent.starter_prompts,
        local_browser_enabled="local_browser_open" in (agent.enabled_tools or []),
        cloud_browser_enabled=cloud_enabled and "cloud_browser_open" in (agent.enabled_tools or []),
    )


@router.get("/api/portal/agents", response_model=list[PortalAgentOut])
async def list_portal_agents(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[PortalAgentOut]:
    agents = await db.scalars(_portal_agents(user).order_by(Agent.created_at))
    cloud_enabled = get_runtime().enabled
    return [_to_portal_out(a, cloud_enabled=cloud_enabled) for a in agents]


@router.get("/api/portal/agents/{agent_id}", response_model=PortalAgentOut)
async def get_portal_agent(
    agent_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PortalAgentOut:
    agent = await db.scalar(_portal_agents(user).where(Agent.id == agent_id))
    if not agent:
        raise HTTPException(status_code=404, detail="智能体不存在或无权访问")
    return _to_portal_out(agent, cloud_enabled=get_runtime().enabled)
