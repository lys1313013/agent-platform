"""Cron job management routes — CRUD for scheduled tasks."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser, ExecutionUser
from agent_platform.core.execution_scope import ExecutionAccessError
from agent_platform.cron_jobs.service import CronJobConflict, CronJobService
from agent_platform.db.connection import get_db
from agent_platform.db.models import CronJob, CronJobRun

router = APIRouter(prefix="/api/cron-jobs", tags=["cron-jobs"])


async def _owned_job(db: AsyncSession, job_id: UUID, actor_user_id: UUID) -> CronJob:
    try:
        job = await CronJobService.get_job(db, job_id, None, actor_user_id=actor_user_id)
    except ExecutionAccessError as error:
        raise HTTPException(403, str(error)) from error
    if job is None:
        raise HTTPException(404, "Cron job not found")
    return job


# ---- Schemas ----


class CronJobOut(BaseModel):
    id: UUID
    agent_id: UUID | None = None
    model_id: UUID | None = None
    name: str
    cron_expr: str | None = None
    run_at: datetime | None = None
    message: str | None = None
    task_config: dict
    channel_id: UUID | None = None
    channel_binding_id: UUID | None = None
    is_active: bool
    last_run_at: datetime | None = None

    model_config = {"from_attributes": True}

    @classmethod
    def from_model(cls, j: CronJob) -> CronJobOut:
        return cls(
            id=j.id,
            agent_id=j.agent_id,
            model_id=j.model_id,
            name=j.name,
            cron_expr=j.cron_expr,
            run_at=j.run_at,
            message=j.message,
            task_config=j.task_config or {},
            channel_id=j.channel_id,
            channel_binding_id=j.channel_binding_id,
            is_active=j.is_active,
            last_run_at=j.last_run_at,
        )


class CronJobCreate(BaseModel):
    request_id: UUID | None = None
    allow_duplicate: bool = False
    name: str = Field(..., min_length=1, max_length=256)
    agent_id: UUID | None = None
    model_id: UUID | None = None
    cron_expr: str | None = Field(default=None, max_length=128)
    run_at: datetime | None = None
    message: str | None = None
    task_config: dict = Field(default_factory=dict)
    channel_id: UUID | None = None
    channel_binding_id: UUID | None = None
    is_active: bool = True


class CronJobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=256)
    agent_id: UUID | None = None
    model_id: UUID | None = None
    cron_expr: str | None = Field(default=None, max_length=128)
    run_at: datetime | None = None
    message: str | None = None
    task_config: dict | None = None
    channel_id: UUID | None = None
    channel_binding_id: UUID | None = None
    is_active: bool | None = None


class CronJobListResponse(BaseModel):
    items: list[CronJobOut]
    total: int


class CronJobRunOut(BaseModel):
    id: UUID
    job_id: UUID
    user_id: UUID
    status: str
    session_id: UUID | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    output: str | None = None
    error: str | None = None
    delivery_status: str = "unknown"
    delivery_reason: str | None = None
    delivery_error: str | None = None
    job_name: str | None = None

    model_config = {"from_attributes": True}


class CronJobRunListResponse(BaseModel):
    items: list[CronJobRunOut]
    total: int


async def _page(db: AsyncSession, query: Select, limit: int, offset: int):
    # An uncorrelated count lets the page use a LIMIT index scan while the
    # count can use its own narrow plan. Both share one DB snapshot and trip.
    count = query.order_by(None).with_only_columns(func.count(), maintain_column_froms=True)
    page = query.add_columns(count.correlate(None).scalar_subquery()).limit(limit).offset(offset)
    rows = (await db.execute(page)).all()
    if rows:
        return rows, rows[0][-1]
    # A page beyond the end has no row to carry the total.
    return rows, await db.scalar(count) if offset else 0


# ---- Endpoints ----


@router.get("", response_model=CronJobListResponse)
async def list_cron_jobs(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> CronJobListResponse:
    """List the caller's cron jobs in the selected tenant."""
    # CurrentUser has already checked this exact tenant and actor.
    query = CronJobService.jobs_query(user.tenant_id, actor_user_id=user.id)
    rows, total = await _page(db, query, limit, offset)
    return CronJobListResponse(
        items=[CronJobOut.from_model(job) for job, _ in rows],
        total=total,
    )


@router.post("", response_model=CronJobOut, status_code=201)
async def create_cron_job(
    req: CronJobCreate,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    request: Request,
) -> dict:
    """Create a new cron job."""
    if not req.cron_expr and not req.run_at:
        raise HTTPException(
            status_code=400,
            detail="Either cron_expr or run_at must be provided",
        )

    try:
        job = await CronJobService.create_job(
            db=db,
            tenant_id=user.tenant_id,
            user_id=user.id,
            name=req.name,
            agent_id=req.agent_id,
            model_id=req.model_id,
            message=req.message,
            cron_expr=req.cron_expr,
            run_at=req.run_at,
            task_config=req.task_config,
            channel_id=req.channel_id,
            channel_binding_id=req.channel_binding_id,
            is_active=req.is_active,
            request_id=req.request_id, allow_duplicate=req.allow_duplicate,
        )
    except ExecutionAccessError as error:
        raise HTTPException(403, str(error)) from error
    except CronJobConflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    await db.commit()

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.add_job(job)

    return CronJobOut.from_model(job).model_dump(mode="json")


@router.get("/runs", response_model=CronJobRunListResponse)
async def list_all_cron_job_runs(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    job_id: UUID | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> CronJobRunListResponse:
    """List the caller's run records in the selected tenant.

    Supports filtering by job (tenant-validated) and status, with
    server-side pagination. Deleted jobs keep their history without a name.
    """
    filters = [CronJobRun.tenant_id == user.tenant_id, CronJobRun.user_id == user.id]

    if job_id is not None:
        job = await _owned_job(db, job_id, user.id)
        if not job:
            raise HTTPException(status_code=404, detail="Cron job not found")
        filters.append(CronJobRun.job_id == job_id)

    if status:
        filters.append(CronJobRun.status == status)

    runs_stmt = (
        select(CronJobRun, CronJob.name)
        .outerjoin(CronJob, (CronJob.id == CronJobRun.job_id)
                   & (CronJob.tenant_id == CronJobRun.tenant_id)
                   & (CronJob.user_id == CronJobRun.user_id))
        .where(*filters)
        .order_by(CronJobRun.started_at.desc(), CronJobRun.id.desc())
    )
    rows, total = await _page(db, runs_stmt, limit, offset)

    items: list[CronJobRunOut] = []
    for run, job_name, _ in rows:
        item = CronJobRunOut.model_validate(run)
        item.job_name = job_name
        items.append(item)

    return CronJobRunListResponse(items=items, total=total)


@router.get("/{job_id}", response_model=CronJobOut)
async def get_cron_job(
    job_id: UUID,
    user: ExecutionUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Get a single cron job."""
    job = await _owned_job(db, job_id, user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    return CronJobOut.from_model(job).model_dump(mode="json")


@router.put("/{job_id}", response_model=CronJobOut)
async def update_cron_job(
    job_id: UUID,
    req: CronJobUpdate,
    user: ExecutionUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    request: Request,
) -> dict:
    """Update a cron job."""
    try:
        job = await CronJobService.update_job(
            db=db,
            job_id=job_id,
            tenant_id=None,
            actor_user_id=user.id,
            name=req.name,
            agent_id=req.agent_id,
            model_id=req.model_id,
            message=req.message,
            cron_expr=req.cron_expr,
            run_at=req.run_at,
            task_config=req.task_config,
            channel_id=req.channel_id,
            channel_binding_id=req.channel_binding_id,
            clear_channel="channel_id" in req.model_fields_set and req.channel_id is None,
            clear_model="model_id" in req.model_fields_set and req.model_id is None,
            is_active=req.is_active,
        )
    except ExecutionAccessError as error:
        raise HTTPException(403, str(error)) from error
    except CronJobConflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    await db.commit()

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.update_job(job)

    return CronJobOut.from_model(job).model_dump(mode="json")


@router.delete("/{job_id}", status_code=204)
async def delete_cron_job(
    job_id: UUID,
    user: ExecutionUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    request: Request,
) -> None:
    """Delete a cron job."""
    try:
        deleted = await CronJobService.delete_job(db, job_id, None, actor_user_id=user.id)
    except ExecutionAccessError as error:
        raise HTTPException(403, str(error)) from error
    if not deleted:
        raise HTTPException(status_code=404, detail="Cron job not found")
    await db.commit()

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.remove_job(job_id)


@router.post("/{job_id}/run", status_code=200)
async def run_cron_job_now(
    job_id: UUID,
    user: ExecutionUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    request: Request,
) -> dict:
    """Manually trigger a single execution of a cron job.

    Reuses the exact same pipeline as the scheduler trigger: creates a run
    record, runs the job's agent, and finalizes the record with output/error.
    """
    job = await _owned_job(db, job_id, user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")

    if job.is_suspended:
        raise HTTPException(409, "该任务已由租户管理员暂停")
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="调度器未初始化")

    await scheduler.run_now(job_id)
    return {"ok": True}


@router.get("/{job_id}/runs", response_model=CronJobRunListResponse)
async def list_cron_job_runs(
    job_id: UUID,
    user: ExecutionUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> CronJobRunListResponse:
    """List execution logs for a cron job."""
    job = await _owned_job(db, job_id, user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")

    runs_stmt = (
        select(CronJobRun)
        .where(CronJobRun.job_id == job_id, CronJobRun.user_id == user.id, CronJobRun.tenant_id == job.tenant_id)
        .order_by(CronJobRun.started_at.desc(), CronJobRun.id.desc())
    )
    rows, total = await _page(db, runs_stmt, limit, offset)

    return CronJobRunListResponse(
        items=[CronJobRunOut.model_validate(run) for run, _ in rows],
        total=total,
    )
