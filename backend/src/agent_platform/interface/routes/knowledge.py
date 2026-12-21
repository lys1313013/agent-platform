"""Knowledge base management routes + RAGFlow global settings."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser, SuperAdminUser
from agent_platform.auth.permissions import (
    audit,
    can_manage,
    check_creation,
    is_tenant_admin,
    require_management,
    require_operational,
    tenant_role,
    visible_filter,
)
from agent_platform.db.connection import get_db
from agent_platform.db.models import AgentKnowledgeBase, DatasetGrant, KnowledgeBase, SystemConfig
from agent_platform.knowledge.ragflow_client import RagflowError, retrieve, test_connection

router = APIRouter(tags=["knowledge"])


# ---- Schemas ----


class KnowledgeBaseOut(BaseModel):
    id: UUID
    name: str
    dataset_id: str
    description: str | None = None
    is_active: bool
    tenant_id: UUID
    created_by: UUID
    visibility: str = "tenant"
    can_edit: bool = False
    tenant_owned: bool = False

    model_config = {"from_attributes": True}


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    dataset_id: str = Field(..., min_length=1, max_length=256)
    description: str | None = None
    is_active: bool = True
    tenant_owned: bool = False
    visibility: str = Field(default="private", pattern="^(tenant|private)$")


class KnowledgeBaseUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    dataset_id: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = None
    is_active: bool | None = None
    visibility: str | None = Field(default=None, pattern="^(tenant|private)$")


class RagflowSettingsOut(BaseModel):
    base_url: str = ""
    has_api_key: bool = False


class RagflowSettingsUpdate(BaseModel):
    base_url: str | None = None
    api_key: str | None = None


class TestResultOut(BaseModel):
    success: bool
    message: str
    records_count: int = 0


class RetrievalRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    score_threshold: float = Field(default=0.0, ge=0.0, le=1.0)


class RetrievalRecord(BaseModel):
    content: str
    score: float
    title: str | None = None
    metadata: dict | None = None


class RetrievalResult(BaseModel):
    success: bool
    records: list[RetrievalRecord] = []
    message: str | None = None
    query_time_ms: float = 0.0


# ---- Knowledge Base CRUD ----


def _knowledge_base_visible_to(user):
    return visible_filter(KnowledgeBase, user.id, user.tenant_id)


class DatasetAssignment(BaseModel):
    tenant_id: UUID
    user_id: UUID
    dataset_id: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_-]+$")


@router.get("/api/admin/dataset-grants")
async def list_grants(user: CurrentUser, db: Annotated[AsyncSession, Depends(get_db)]) -> list[str]:
    return list(await db.scalars(select(DatasetGrant.dataset_id).where(
        DatasetGrant.user_id == user.id, DatasetGrant.tenant_id == user.tenant_id)))


@router.get("/api/admin/tenants/{tenant_id}/dataset-grants")
async def tenant_grants(tenant_id: UUID, actor: SuperAdminUser,
                        db: Annotated[AsyncSession, Depends(get_db)]) -> list[DatasetAssignment]:
    grants = await db.scalars(select(DatasetGrant).where(DatasetGrant.tenant_id == tenant_id))
    return [DatasetAssignment.model_validate(grant, from_attributes=True) for grant in grants]


@router.post("/api/admin/dataset-grants", status_code=204)
async def assign_dataset(req: DatasetAssignment, actor: SuperAdminUser,
                         db: Annotated[AsyncSession, Depends(get_db)]) -> None:
    if not await tenant_role(db, req.user_id, req.tenant_id):
        raise HTTPException(404, "请选择有效的租户成员")
    await _ensure_dataset_unowned(db, req.dataset_id)
    if await db.get(DatasetGrant, req.dataset_id):
        raise HTTPException(409, "数据集已授权，请先撤销原授权")
    db.add(DatasetGrant(**req.model_dump(), granted_by=actor.id))
    audit(db, actor.id, req.tenant_id, "dataset.grant", req.user_id, dataset=req.dataset_id)
    await db.flush()


@router.delete("/api/admin/tenants/{tenant_id}/dataset-grants/{dataset_id}", status_code=204)
async def revoke_dataset(tenant_id: UUID, dataset_id: str, actor: SuperAdminUser,
                         db: Annotated[AsyncSession, Depends(get_db)]) -> None:
    grant = await db.scalar(select(DatasetGrant).where(DatasetGrant.tenant_id == tenant_id,
        DatasetGrant.dataset_id == dataset_id).with_for_update())
    if not grant:
        raise HTTPException(404, "授权不存在或已使用")
    audit(db, actor.id, tenant_id, "dataset.revoke", grant.user_id, dataset=dataset_id)
    await db.delete(grant)
    await db.flush()


@router.get("/api/admin/knowledge-bases", response_model=list[KnowledgeBaseOut])
async def list_knowledge_bases(
    admin: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    result = await db.execute(
        select(KnowledgeBase)
        .where(_knowledge_base_visible_to(admin))
        .order_by(KnowledgeBase.created_at)
    )
    items = result.scalars().all()
    manager = await is_tenant_admin(db, admin.id, admin.tenant_id) if any(kb.tenant_owned for kb in items) else False
    return [
        {
            "id": kb.id,
            "name": kb.name,
            "dataset_id": kb.dataset_id if can_manage(kb, admin.id, admin.tenant_id, manager) else "",
            "description": kb.description,
            "is_active": kb.is_active,
            "tenant_id": kb.tenant_id,
            "created_by": kb.created_by,
            "visibility": kb.visibility,
            "tenant_owned": kb.tenant_owned,
            "can_edit": can_manage(kb, admin.id, admin.tenant_id, manager),
        }
        for kb in items
    ]


async def _ensure_dataset_unowned(db: AsyncSession, dataset_id: str) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": "dataset:" + dataset_id})
    if await db.scalar(select(KnowledgeBase.id).where(KnowledgeBase.dataset_id == dataset_id).limit(1)):
        raise HTTPException(409, "数据集已绑定知识库")


async def _consume_grant(db: AsyncSession, user, dataset_id: str) -> None:
    grant = await db.scalar(select(DatasetGrant).where(
        DatasetGrant.dataset_id == dataset_id, DatasetGrant.user_id == user.id,
        DatasetGrant.tenant_id == user.tenant_id).with_for_update())
    if not grant:
        raise HTTPException(403, "请先由平台管理员将此数据集授权给当前租户中的本人账号")
    await _ensure_dataset_unowned(db, dataset_id)
    await db.delete(grant)


@router.post("/api/admin/knowledge-bases", response_model=KnowledgeBaseOut)
async def create_knowledge_base(
    req: KnowledgeBaseCreate,
    admin: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    await check_creation(db, admin, req.tenant_owned, req.visibility)
    await _consume_grant(db, admin, req.dataset_id)
    kb = KnowledgeBase(
        name=req.name,
        dataset_id=req.dataset_id,
        description=req.description,
        is_active=req.is_active,
        tenant_id=admin.tenant_id,
        created_by=admin.id,
        visibility=req.visibility,
        tenant_owned=req.tenant_owned,
    )
    db.add(kb)
    await db.flush()
    return {
        "id": kb.id,
        "name": kb.name,
        "dataset_id": kb.dataset_id,
        "description": kb.description,
        "is_active": kb.is_active,
        "tenant_id": kb.tenant_id,
        "created_by": kb.created_by,
        "visibility": kb.visibility,
        "tenant_owned": kb.tenant_owned,
        "can_edit": True,
    }


@router.put("/api/admin/knowledge-bases/{kb_id}", response_model=KnowledgeBaseOut)
async def update_knowledge_base(
    kb_id: UUID,
    req: KnowledgeBaseUpdate,
    admin: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id, KnowledgeBase.tenant_id == admin.tenant_id
        )
    )
    kb = result.scalar_one_or_none()
    if not kb:
        raise HTTPException(status_code=404, detail="知识库不存在")
    await require_management(db, kb, admin)

    if req.name is not None:
        kb.name = req.name
    if req.dataset_id is not None and req.dataset_id != kb.dataset_id:
        await _consume_grant(db, admin, req.dataset_id)
        kb.dataset_id = req.dataset_id
    if req.description is not None:
        kb.description = req.description
    require_operational(kb)
    if req.is_active is not None:
        kb.is_active = req.is_active
    if req.visibility is not None:
        await check_creation(db, admin, kb.tenant_owned, req.visibility)
        kb.visibility = req.visibility

    await db.flush()
    return {
        "id": kb.id,
        "name": kb.name,
        "dataset_id": kb.dataset_id,
        "description": kb.description,
        "is_active": kb.is_active,
        "tenant_id": kb.tenant_id,
        "created_by": kb.created_by,
        "visibility": kb.visibility,
        "tenant_owned": kb.tenant_owned,
        "can_edit": True,
    }


@router.delete("/api/admin/knowledge-bases/{kb_id}")
async def delete_knowledge_base(
    kb_id: UUID,
    admin: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id, KnowledgeBase.tenant_id == admin.tenant_id
        )
    )
    kb = result.scalar_one_or_none()
    if not kb:
        raise HTTPException(status_code=404, detail="知识库不存在")
    await require_management(db, kb, admin)

    # Clean up agent bindings
    await db.execute(
        AgentKnowledgeBase.__table__.delete().where(
            AgentKnowledgeBase.__table__.c.knowledge_base_id == kb_id
        )
    )

    await db.delete(kb)
    await db.flush()
    return {"message": "知识库已删除"}


@router.post("/api/admin/knowledge-bases/{kb_id}/test", response_model=TestResultOut)
async def test_knowledge_base(
    kb_id: UUID,
    admin: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Test connection by querying RAGFlow with a dummy query."""
    result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id, _knowledge_base_visible_to(admin)
        )
    )
    kb = result.scalar_one_or_none()
    if not kb:
        raise HTTPException(status_code=404, detail="知识库不存在")

    if not kb.is_active:
        raise HTTPException(409, "知识库已停用")
    # Load RAGFlow config
    config_result = await db.execute(
        select(SystemConfig).where(
            SystemConfig.key.in_(["ragflow_base_url", "ragflow_api_key"])
        )
    )
    config = {r.key: r.value for r in config_result.scalars().all()}
    base_url = config.get("ragflow_base_url", "")
    api_key = config.get("ragflow_api_key", "")

    if not base_url:
        return {"success": False, "message": "RAGFlow base_url 未配置", "records_count": 0}
    if not api_key:
        return {"success": False, "message": "RAGFlow api_key 未配置", "records_count": 0}

    try:
        records_count = await test_connection(
            base_url=base_url,
            api_key=api_key,
            dataset_id=kb.dataset_id,
        )
        return {
            "success": True,
            "message": f"连接成功，返回 {records_count} 条结果",
            "records_count": records_count,
        }
    except RagflowError as e:
        return {"success": False, "message": str(e), "records_count": 0}
    except Exception as e:
        return {"success": False, "message": f"未知错误：{e}", "records_count": 0}


@router.post("/api/admin/knowledge-bases/{kb_id}/retrieval", response_model=RetrievalResult)
async def retrieval_knowledge_base(
    kb_id: UUID,
    req: RetrievalRequest,
    admin: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Test retrieval by querying RAGFlow with a custom query."""
    import time

    start = time.time()

    result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id, _knowledge_base_visible_to(admin)
        )
    )
    kb = result.scalar_one_or_none()
    if not kb:
        raise HTTPException(status_code=404, detail="知识库不存在")

    if not kb.is_active:
        raise HTTPException(409, "知识库已停用")
    # Load RAGFlow config
    config_result = await db.execute(
        select(SystemConfig).where(
            SystemConfig.key.in_(["ragflow_base_url", "ragflow_api_key"])
        )
    )
    config = {r.key: r.value for r in config_result.scalars().all()}
    base_url = config.get("ragflow_base_url", "")
    api_key = config.get("ragflow_api_key", "")

    if not base_url:
        return {"success": False, "message": "RAGFlow base_url 未配置", "records": []}
    if not api_key:
        return {"success": False, "message": "RAGFlow api_key 未配置", "records": []}

    try:
        records = await retrieve(
            base_url=base_url,
            api_key=api_key,
            dataset_ids=[kb.dataset_id],
            query=req.query,
            top_k=req.top_k,
            score_threshold=req.score_threshold,
        )
        elapsed_ms = (time.time() - start) * 1000

        # Transform records to match RetrievalRecord schema
        transformed = []
        for r in records:
            transformed.append({
                "content": r.get("content", ""),
                "score": r.get("score", 0.0),
                "title": r.get("title"),
                "metadata": r.get("metadata"),
            })

        return {
            "success": True,
            "records": transformed,
            "query_time_ms": round(elapsed_ms, 2),
        }
    except RagflowError as e:
        return {"success": False, "message": str(e), "records": []}
    except Exception as e:
        return {"success": False, "message": f"检索失败：{e}", "records": []}


# ---- RAGFlow Global Settings ----


@router.get("/api/admin/settings/ragflow", response_model=RagflowSettingsOut)
async def get_ragflow_settings(
    _admin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    result = await db.execute(
        select(SystemConfig).where(
            SystemConfig.key.in_(["ragflow_base_url", "ragflow_api_key"])
        )
    )
    config = {r.key: r.value for r in result.scalars().all()}
    return {
        "base_url": config.get("ragflow_base_url", ""),
        "has_api_key": bool(config.get("ragflow_api_key", "")),
    }


@router.put("/api/admin/settings/ragflow", response_model=RagflowSettingsOut)
async def update_ragflow_settings(
    req: RagflowSettingsUpdate,
    _admin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    updates: dict[str, str] = {}
    if req.base_url is not None:
        updates["ragflow_base_url"] = req.base_url
    if req.api_key is not None:
        updates["ragflow_api_key"] = req.api_key

    for key, value in updates.items():
        # Upsert
        result = await db.execute(
            select(SystemConfig).where(SystemConfig.key == key)
        )
        config = result.scalar_one_or_none()
        if config:
            config.value = value
        else:
            db.add(SystemConfig(key=key, value=value))

    await db.flush()

    # Reload
    result = await db.execute(
        select(SystemConfig).where(
            SystemConfig.key.in_(["ragflow_base_url", "ragflow_api_key"])
        )
    )
    config_map = {r.key: r.value for r in result.scalars().all()}
    return {
        "base_url": config_map.get("ragflow_base_url", ""),
        "has_api_key": bool(config_map.get("ragflow_api_key", "")),
    }
