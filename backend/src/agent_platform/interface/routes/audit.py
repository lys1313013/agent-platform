"""Platform audit and a restricted tenant view of operations."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import AdminUser, DbSession, SuperAdminUser
from agent_platform.db.connection import get_db
from agent_platform.db.models import AuditLog

router = APIRouter(prefix="/api/admin/audit-logs", tags=["audit"])


class AuditLogItem(BaseModel):
    id: int
    user_id: UUID | None
    tenant_id: UUID | None
    action: str
    resource: str | None
    details: dict | None
    created_at: datetime


class AuditLogPage(BaseModel):
    items: list[AuditLogItem]
    total: int


@router.get("", response_model=AuditLogPage)
async def list_audit_logs(
    _admin: SuperAdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    action: str | None = None,
    user_id: UUID | None = None,
    tenant_id: UUID | None = None,
) -> AuditLogPage:
    conds = []
    if action:
        conds.append(AuditLog.action == action)
    if user_id:
        conds.append(AuditLog.user_id == user_id)
    if tenant_id:
        conds.append(AuditLog.tenant_id == tenant_id)

    total = int(await db.scalar(
        select(func.count(AuditLog.id)).where(*conds)
    ) or 0)
    rows = list((await db.scalars(
        select(AuditLog)
        .where(*conds)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all())
    return AuditLogPage(
        items=[
            AuditLogItem(
                id=row.id,
                user_id=row.user_id,
                tenant_id=row.tenant_id,
                action=row.action,
                resource=row.resource,
                details=row.details,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=total,
    )


def tenant_details(action: str, details: dict | None) -> dict:
    """Only known administrative events may expose their typed fields to tenant managers."""
    values = details or {}
    result = {}
    if isinstance(values.get("status"), int):
        result["status"] = values["status"]
    if action.startswith("membership."):
        for key in ("before", "after", "source"):
            if values.get(key) in ("member", "admin", "api", "cli"):
                result[key] = values[key]
    if action == "tenant.limits":
        for key in ("before", "after"):
            limit = values.get(key)
            if isinstance(limit, dict):
                result[key] = {k: v for k, v in limit.items()
                               if k in ("monthly_token_limit", "active_job_limit", "agent_api_enabled")
                               and (v is None or isinstance(v, int))}
    if action == "tenant.active" and isinstance(values.get("active"), bool):
        result["active"] = values["active"]
    if action.endswith((".suspend", ".release")) and isinstance(values.get("reason"), str):
        result["reason"] = values["reason"][:200]
    return result


@router.get("/tenant", response_model=AuditLogPage)
async def tenant_audit(
    admin: AdminUser, db: DbSession, page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100), action: str | None = None, user_id: UUID | None = None,
) -> AuditLogPage:
    result = await list_audit_logs(admin, db, page=page, page_size=page_size, action=action,
                                   user_id=user_id, tenant_id=admin.tenant_id)
    for item in result.items:
        # Historic rows may contain private request paths, client IPs or arbitrary fields.
        if item.resource:
            try:
                UUID(item.resource)
            except ValueError:
                item.resource = None
        item.details = tenant_details(item.action, item.details)
    return result
