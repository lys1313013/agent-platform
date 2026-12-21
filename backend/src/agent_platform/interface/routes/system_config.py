"""Admin system-config routes — global key-value settings."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import SuperAdminUser
from agent_platform.core.auto_title import (
    DEFAULT_PROMPT,
    load_auto_title_config,
    save_auto_title_config,
)
from agent_platform.db.connection import get_db

router = APIRouter(prefix="/api/admin/system-config", tags=["system-config"])


class AutoTitleConfigOut(BaseModel):
    model_id: UUID | None = None
    prompt: str
    default_prompt: str


class AutoTitleConfigUpdate(BaseModel):
    model_id: UUID | None = None
    prompt: str = Field(default="", max_length=4000)


@router.get("/auto-title", response_model=AutoTitleConfigOut)
async def get_auto_title_config(
    _admin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    config = await load_auto_title_config(db)
    return {
        "model_id": config.model_id,
        "prompt": config.prompt,
        "default_prompt": DEFAULT_PROMPT,
    }


@router.put("/auto-title", response_model=AutoTitleConfigOut)
async def update_auto_title_config(
    req: AutoTitleConfigUpdate,
    _admin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    prompt = req.prompt.strip() or DEFAULT_PROMPT
    # Older clients may echo the pre-upgrade ID. New choices belong to the tenant.
    previous = await load_auto_title_config(db)
    if "model_id" in req.model_fields_set and req.model_id not in (None, previous.model_id):
        raise HTTPException(422, "请由租户管理员在租户设置中选择标题模型")
    model_id = req.model_id if "model_id" in req.model_fields_set else previous.model_id
    await save_auto_title_config(db, model_id=model_id, prompt=prompt)
    return {
        "model_id": model_id,
        "prompt": prompt,
        "default_prompt": DEFAULT_PROMPT,
    }
