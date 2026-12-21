"""Workspace management routes — CRUD + file browsing + presigned URLs."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from minio.error import S3Error
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.db.connection import get_db
from agent_platform.interface.headers import attachment_disposition
from agent_platform.sandbox.models import Sandbox
from agent_platform.storage.client import ObjectStorage
from agent_platform.storage.workspace import WorkspaceStorage
from agent_platform.workspaces.identity import sandbox_owner
from agent_platform.workspaces.service import WorkspaceService

logger = structlog.get_logger()

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])

# The server-proxied path is a small-file fallback; large uploads use presigned URLs.
_MAX_SERVER_UPLOAD_BYTES = 50 * 1024 * 1024


# ---- Helpers ----


def _get_workspace_storage() -> WorkspaceStorage | None:
    """Create a WorkspaceStorage instance. Returns None if MinIO is unavailable."""
    try:
        storage = ObjectStorage()
        return WorkspaceStorage(storage)
    except Exception as e:
        logger.warning("workspace_storage_unavailable", error=str(e))
        return None


async def _get_live_sandbox(request: Request, user_id: UUID, workspace) -> Sandbox | None:
    mgr = getattr(request.app.state, "sandbox_mgr", None)
    if mgr is None or workspace.tenant_id is None:
        return None
    try:
        return await mgr.reconcile_uploaded_workspace(sandbox_owner(user_id, workspace.tenant_id), str(workspace.id), workspace.slug)
    except Exception as exc:
        logger.warning("live_workspace_refresh_failed", error=str(exc))
        return None


# ---- Schemas ----


class WorkspaceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str | None = None


class WorkspaceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=128)
    description: str | None = None


class WorkspaceOut(BaseModel):
    tenant_id: UUID | None = None
    id: UUID
    name: str
    slug: str
    description: str | None = None
    file_count: int = 0
    total_size_bytes: int = 0
    is_default: bool = False
    last_synced_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FileEntryOut(BaseModel):
    path: str
    size: int
    is_dir: bool = False


class FileListOut(BaseModel):
    entries: list[FileEntryOut]
    source: str  # "sandbox" (live container) | "storage" (MinIO)


class UploadedFileOut(BaseModel):
    path: str
    size: int
    sandbox_sync_status: Literal["pending"] | None = None


class PresignedUrlOut(BaseModel):
    url: str
    object_key: str | None = None
    expires_in: int


class UploadRequest(BaseModel):
    path: str = Field(..., description="Target file path in workspace")


# ---- Workspace CRUD ----


@router.post("", response_model=WorkspaceOut, status_code=201)
async def create_workspace(
    req: WorkspaceCreate,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> WorkspaceOut:
    """Create a new workspace."""
    workspace = await WorkspaceService.create_workspace(
        db=db,
        user_id=user.id, tenant_id=user.tenant_id,
        name=req.name,
        description=req.description,
    )
    return WorkspaceOut.model_validate(workspace)


@router.get("", response_model=list[WorkspaceOut])
async def list_workspaces(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    include_archive: bool = False,
) -> list[WorkspaceOut]:
    """List all workspaces for the current user."""
    workspaces = await WorkspaceService.list_workspaces(
        db=db,
        user_id=user.id, tenant_id=user.tenant_id,
        limit=limit,
        offset=offset, include_archive=include_archive,
    )
    return [WorkspaceOut.model_validate(w) for w in workspaces]


@router.get("/{workspace_id}", response_model=WorkspaceOut)
async def get_workspace(
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> WorkspaceOut:
    """Get workspace details."""
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id, include_archive=True)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return WorkspaceOut.model_validate(workspace)


@router.put("/{workspace_id}", response_model=WorkspaceOut)
async def update_workspace(
    workspace_id: UUID,
    req: WorkspaceUpdate,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> WorkspaceOut:
    """Update workspace metadata."""
    workspace = await WorkspaceService.update_workspace(
        db=db,
        workspace_id=workspace_id,
        user_id=user.id, tenant_id=user.tenant_id,
        name=req.name,
        description=req.description,
    )
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return WorkspaceOut.model_validate(workspace)


@router.delete("/{workspace_id}", status_code=204)
async def delete_workspace(
    request: Request,
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Delete a workspace and all its files from MinIO."""
    # Authorize ownership and reject the default workspace before touching
    # object storage: a database rollback cannot restore deleted objects.
    try:
        deleted = await WorkspaceService.delete_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(503, "Object storage unavailable")
    mgr = getattr(request.app.state, "sandbox_mgr", None)
    if mgr is None:
        await asyncio.to_thread(ws_storage.delete_workspace, str(workspace_id))
    else:
        await mgr.delete_workspace_data(sandbox_owner(user.id, user.tenant_id), str(workspace_id), ws_storage)


# ---- File browsing ----


@router.get("/{workspace_id}/files", response_model=FileListOut)
async def list_files(
    request: Request,
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    path: str = Query("", description="Subdirectory path to list"),
) -> FileListOut:
    """
    List files and directories in a workspace.

    Prefers reading live from the running sandbox container (freshest view);
    falls back to MinIO when no sandbox is active or the live read fails.
    """
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id, include_archive=True)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    mgr = getattr(request.app.state, "sandbox_mgr", None)
    sandbox = await _get_live_sandbox(request, user.id, workspace)
    if sandbox is not None and mgr is not None:
        try:
            entries = await WorkspaceStorage.list_files_live(mgr, sandbox, path, workspace.slug)
            if entries is not None:
                return FileListOut(
                    entries=[FileEntryOut(path=e.path, size=e.size, is_dir=e.is_dir) for e in entries],
                    source="sandbox",
                )
        except Exception as e:
            logger.warning("live_list_failed", workspace_id=str(workspace_id), error=str(e))

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(status_code=503, detail="Object storage unavailable")

    entries = await asyncio.to_thread(ws_storage.list_files, str(workspace_id), path)
    return FileListOut(
        entries=[FileEntryOut(path=e.path, size=e.size, is_dir=e.is_dir) for e in entries],
        source="storage",
    )


# ---- Presigned URL upload/download ----


@router.post("/{workspace_id}/files/upload", response_model=PresignedUrlOut)
async def presign_upload(
    workspace_id: UUID,
    req: UploadRequest,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PresignedUrlOut:
    """Generate a presigned URL for direct file upload to MinIO."""
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(status_code=503, detail="Object storage unavailable")

    url = await asyncio.to_thread(ws_storage.presign_upload, str(workspace_id), req.path)
    from agent_platform.core.config import settings
    return PresignedUrlOut(
        url=url,
        object_key=ws_storage._object_key(str(workspace_id), req.path),
        expires_in=settings.storage.presign_expire_seconds,
    )


@router.get("/{workspace_id}/files/download", response_model=PresignedUrlOut)
async def presign_download(
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    path: str = Query(..., description="File path to download"),
) -> PresignedUrlOut:
    """Generate a presigned URL for direct file download from MinIO."""
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id, include_archive=True)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(status_code=503, detail="Object storage unavailable")

    if not await asyncio.to_thread(ws_storage.file_exists, str(workspace_id), path):
        raise HTTPException(status_code=404, detail="File not found in workspace")

    url = await asyncio.to_thread(ws_storage.presign_download, str(workspace_id), path)
    from agent_platform.core.config import settings
    return PresignedUrlOut(
        url=url,
        expires_in=settings.storage.presign_expire_seconds,
    )


# ---- Server-proxied upload/download (fallback) ----


@router.post("/{workspace_id}/files/content", status_code=201, response_model_exclude_none=True)
async def upload_file_content(
    request: Request,
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(...),
    path: str = Query(..., description="Target file path in workspace"),
) -> UploadedFileOut:
    """Upload a file directly through the server (fallback for small files)."""
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(status_code=503, detail="Object storage unavailable")

    content = await file.read(_MAX_SERVER_UPLOAD_BYTES + 1)
    if len(content) > _MAX_SERVER_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大，单次上传最多 {_MAX_SERVER_UPLOAD_BYTES // (1024 * 1024)} MB",
        )
    await asyncio.to_thread(ws_storage.put_file, str(workspace_id), path, content)

    result = UploadedFileOut(path=path, size=len(content))
    # Mirror into the live sandbox so the running agent sees it immediately
    mgr = getattr(request.app.state, "sandbox_mgr", None)
    if mgr is not None:
        try:
            await mgr.reconcile_uploaded_workspace(sandbox_owner(user.id, user.tenant_id), str(workspace_id), workspace.slug)
        except Exception as exc:
            logger.warning("workspace_upload_refresh_pending", workspace_id=str(workspace_id), error=str(exc))
            result.sandbox_sync_status = "pending"

    return result


@router.get("/{workspace_id}/files/content")
async def download_file_content(
    request: Request,
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    path: str = Query(..., description="File path to download"),
) -> Response:
    """Download a file directly through the server (fallback)."""
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id, include_archive=True)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    filename = path.rsplit("/", 1)[-1] if "/" in path else path
    headers = {"Content-Disposition": attachment_disposition(filename)}

    # Prefer the live sandbox — it may hold files not yet synced to MinIO
    mgr = getattr(request.app.state, "sandbox_mgr", None)
    sandbox = await _get_live_sandbox(request, user.id, workspace)
    if sandbox is not None and mgr is not None:
        try:
            content = await WorkspaceStorage.read_file_live(mgr, sandbox, path, workspace.slug)
            if content is not None:
                return Response(content=content, media_type="application/octet-stream", headers=headers)
        except Exception as e:
            logger.warning("live_read_failed", workspace_id=str(workspace_id), error=str(e))

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(status_code=503, detail="Object storage unavailable")

    if not await asyncio.to_thread(ws_storage.file_exists, str(workspace_id), path):
        raise HTTPException(status_code=404, detail="File not found in workspace")

    content = await asyncio.to_thread(ws_storage.get_file, str(workspace_id), path)

    return Response(
        content=content,
        media_type="application/octet-stream",
        headers=headers,
    )


@router.delete("/{workspace_id}/files", status_code=204)
async def delete_file(
    request: Request,
    workspace_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    path: str = Query(..., description="File path to delete"),
) -> None:
    """Delete a file from the workspace (MinIO and live sandbox if running)."""
    workspace = await WorkspaceService.get_workspace(db, workspace_id, user.id, tenant_id=user.tenant_id)
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    ws_storage = await asyncio.to_thread(_get_workspace_storage)
    if not ws_storage:
        raise HTTPException(status_code=503, detail="Object storage unavailable")
    mgr = getattr(request.app.state, "sandbox_mgr", None)
    try:
        if mgr is None:
            deleted = await asyncio.to_thread(ws_storage.delete_file, str(workspace_id), path)
        else:
            deleted = await mgr.delete_workspace_path(
                sandbox_owner(user.id, user.tenant_id), str(workspace_id), workspace.slug, path, ws_storage,
            )
    except S3Error as exc:
        if exc.code == "PreconditionFailed":
            raise HTTPException(409, "File changed during deletion; refresh and retry") from exc
        raise
    if not deleted:
        raise HTTPException(status_code=404, detail="File not found in workspace")
