"""Skill management routes — CRUD + search + versioning for the Web UI."""

from __future__ import annotations

import base64
import io
import json
import os
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.db.connection import get_db
from agent_platform.db.models import Skill
from agent_platform.interface.headers import attachment_disposition
from agent_platform.skills.contracts import SkillError
from agent_platform.skills.service import SkillService, skill_filter
from agent_platform.skills.sh_client import (
    SkillsShError,
    fetch_skill,
    parse_skills_sh_input,
    search_skills_sh,
)
from agent_platform.skills.storage import SCRIPT_EXTENSIONS, SkillStorage


class SkillRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                return await original(request)
            except SkillError as exc:
                status = 409 if exc.code in {"version_conflict", "name_conflict", "busy"} else 502 if exc.code == "storage_unavailable" else 400
                raise HTTPException(status_code=status, detail=exc.payload()) from exc
        return handler


async def skill_management_db(user: CurrentUser, db: Annotated[AsyncSession, Depends(get_db)]):
    db.info["skill_management"] = (user.id, user.tenant_id)
    try:
        yield db
    finally:
        db.info.pop("skill_management", None)


SkillDB = Annotated[AsyncSession, Depends(skill_management_db)]


router = APIRouter(prefix="/api/skills", tags=["skills"], route_class=SkillRoute)

# ---- File validation constants ----
MAX_FILE_SIZE = 1 * 1024 * 1024  # 1 MB per file
MAX_TOTAL_FILES_SIZE = 10 * 1024 * 1024  # 10 MB total
VALID_FILE_TYPES = {"script", "reference", "asset"}


# ---- Schemas ----


class SkillOut(BaseModel):
    can_edit: bool = True
    provenance: dict = Field(default_factory=dict)
    verification: dict = Field(default_factory=dict)
    id: UUID
    name: str
    description: str | None = None
    content: str | None = None
    tags: list[str] = Field(default_factory=list)
    category: str
    trigger_condition: str | None = None
    use_count: int
    success_count: int
    is_public: bool
    is_active: bool
    version: int
    files: list[dict] = Field(default_factory=list)
    last_used_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def from_model(cls, s: Skill, viewer: UUID | None = None) -> SkillOut:
        own = viewer is None or s.user_id == viewer
        return cls(
            id=s.id,
            can_edit=own,
            provenance=(s.provenance or {}) if own else {},
            verification=(s.verification or {}) if own else {},
            name=s.name,
            description=s.description,
            content=s.content,
            tags=s.tags or [],
            category=s.category,
            trigger_condition=s.trigger_condition,
            use_count=s.use_count,
            success_count=s.success_count,
            is_public=s.is_public,
            is_active=s.is_active,
            version=s.version,
            files=s.files or [],
            last_used_at=s.last_used_at,
            created_at=s.created_at,
            updated_at=s.updated_at,
        )


class SkillFileInput(BaseModel):
    path: str
    content: str | None = None
    content_base64: str | None = Field(default=None, max_length=1398104)
    description: str = ""

    @model_validator(mode="after")
    def single_source(self):
        if (self.content is None) == (self.content_base64 is None):
            raise ValueError("附件必须提供且只提供 content 或 content_base64")
        return self

    def entry(self):
        try:
            data = base64.b64decode(self.content_base64, validate=True) if self.content_base64 is not None else self.content
        except ValueError as exc:
            raise SkillError("invalid_file", f"附件编码无效：{self.path}") from exc
        return {"path": self.path, "content": data, "description": self.description}


class SkillCreate(BaseModel):
    files: list[SkillFileInput] = Field(default_factory=list, max_length=50)
    name: str = Field(..., min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=2000)
    content: str = Field(..., min_length=1)
    tags: list[str] = Field(default_factory=list)
    category: str = Field(default="general", max_length=64)
    trigger_condition: str | None = None


class SkillUpdate(BaseModel):
    files: list[SkillFileInput] = Field(default_factory=list, max_length=50)
    remove_files: list[str] = Field(default_factory=list, max_length=50)
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = None
    content: str | None = Field(default=None, min_length=1)
    tags: list[str] | None = None
    category: str | None = Field(default=None, max_length=64)
    trigger_condition: str | None = None
    is_active: bool | None = None
    is_public: bool | None = None


class SkillListResponse(BaseModel):
    items: list[SkillOut]
    total: int
    category: str | None = None


class SkillVersionOut(BaseModel):
    snapshot: dict = Field(default_factory=dict)
    id: UUID
    skill_id: UUID
    version: int
    content: str
    created_at: datetime

    model_config = {"from_attributes": True}


class SkillSearchResult(BaseModel):
    can_edit: bool = True
    provenance: dict = Field(default_factory=dict)
    verification: dict = Field(default_factory=dict)
    is_public: bool = False
    id: UUID
    name: str
    description: str | None = None
    category: str
    tags: list[str] = Field(default_factory=list)
    use_count: int
    success_count: int
    version: int
    files: list[dict] = Field(default_factory=list)
    score: float


class SkillsShSearchItem(BaseModel):
    skill_id: str
    name: str
    source: str
    installs: int
    url: str
    stars: int | None = None
    forks: int | None = None
    repo_description: str | None = None
    language: str | None = None
    license: str | None = None


class SkillsShResolveOut(BaseModel):
    source: str
    skill_id: str
    name: str
    description: str | None = None
    category: str
    tags: list[str] = Field(default_factory=list)
    content_preview: str = ""
    files: list[dict] = Field(default_factory=list)
    installs: int | None = None
    stars: int | None = None
    forks: int | None = None
    repo_description: str | None = None
    language: str | None = None
    license: str | None = None


class SkillsShImportEntry(BaseModel):
    source: str = Field(..., min_length=1)
    skill_id: str = Field(..., min_length=1)


class SkillsShImportRequest(BaseModel):
    entries: list[SkillsShImportEntry] = Field(..., min_length=1)


class SkillsShImportResponse(BaseModel):
    imported: list[dict] = Field(default_factory=list)
    errors: list[dict] = Field(default_factory=list)


# ---- Helpers ----


def _get_storage() -> SkillStorage | None:
    """Get SkillStorage, returning None if MinIO is unavailable."""
    try:
        return SkillStorage()
    except Exception:
        return None


async def _lookup_installs(source: str, skill_id: str) -> int | None:
    """Best-effort lookup of a skill's install count from the skills.sh search API."""
    try:
        matches = await search_skills_sh(skill_id, limit=10)
    except SkillsShError:
        return None
    for m in matches:
        if m["source"] == source and m["skill_id"] == skill_id:
            return m["installs"]
    return None


# ---- Endpoints ----


@router.get("/search", response_model=list[SkillSearchResult])
async def search_skills(
    user: CurrentUser,
    db: SkillDB,
    q: str = Query(..., min_length=1, max_length=500),
    category: str | None = Query(default=None),
    top_k: int = Query(default=10, ge=1, le=50),
) -> list[dict]:
    """Search skills by similarity."""
    results = await SkillService.search_skills(
        db, user.id, q, category=category, top_k=top_k
    )
    return [
        SkillSearchResult(
            id=s.id,
            can_edit=s.user_id == user.id,
            provenance=(s.provenance or {}) if s.user_id == user.id else {},
            verification=(s.verification or {}) if s.user_id == user.id else {},
            is_public=s.is_public,
            name=s.name,
            description=s.description,
            category=s.category,
            tags=s.tags or [],
            use_count=s.use_count,
            success_count=s.success_count,
            version=s.version,
            files=s.files or [],
            score=round(score, 4),
        ).model_dump(mode="json")
        for s, score in results
    ]


@router.get("", response_model=SkillListResponse)
async def list_skills(
    user: CurrentUser,
    db: SkillDB,
    category: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """List skills with optional filters."""
    skills = await SkillService.list_skills(
        db, user.id, category=category, is_active=is_active, limit=limit, offset=offset
    )

    count_stmt = select(func.count()).select_from(Skill).where(skill_filter(user.id, user.tenant_id, shared=True))
    if category:
        count_stmt = count_stmt.where(Skill.category == category)
    if is_active is not None:
        count_stmt = count_stmt.where(Skill.is_active == is_active)
    total_result = await db.execute(count_stmt)
    total = total_result.scalar()

    return SkillListResponse(
        items=[SkillOut.from_model(s, user.id) for s in skills],
        total=total,
        category=category,
    ).model_dump(mode="json")


@router.get("/sh/search", response_model=list[SkillsShSearchItem])
async def skills_sh_search(
    user: CurrentUser,
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(default=20, ge=1, le=50),
) -> list[dict]:
    """Search the skills.sh skill marketplace."""
    try:
        return await search_skills_sh(q, limit)
    except SkillsShError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/sh/resolve", response_model=SkillsShResolveOut)
async def skills_sh_resolve(
    user: CurrentUser,
    url: str | None = Query(default=None),
    source: str | None = Query(default=None),
    skill_id: str | None = Query(default=None),
) -> dict:
    """Resolve a skills.sh URL (or source+skill_id) into a skill preview.

    Fetches the skill folder from its backing GitHub repo so the user can
    review name/description/files before importing.
    """
    try:
        if url:
            src, sid = parse_skills_sh_input(url)
        elif source and skill_id:
            src, sid = source, skill_id
        else:
            raise SkillsShError("需要 url 或 source+skill_id")
        data = await fetch_skill(src, sid)
        installs = await _lookup_installs(src, sid)
    except SkillsShError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "source": data["source"],
        "skill_id": data["skill_id"],
        "name": data["name"],
        "description": data["description"],
        "category": data["category"],
        "tags": data["tags"],
        "content_preview": data["content"][:500],
        "files": [
            {"filename": f["filename"], "type": f["type"], "size": len(f["content"])}
            for f in data["files"]
        ],
        "installs": installs,
        "stars": data.get("stars"),
        "forks": data.get("forks"),
        "repo_description": data.get("repo_description"),
        "language": data.get("language"),
        "license": data.get("license"),
    }


@router.post("/sh/import", response_model=SkillsShImportResponse, status_code=201)
async def skills_sh_import(
    req: SkillsShImportRequest,
    user: CurrentUser,
    db: SkillDB,
) -> dict:
    """Import skills from skills.sh by fetching their GitHub folders."""
    storage = _get_storage()
    imported: list[dict] = []
    errors: list[dict] = []
    for entry in req.entries:
        try:
            data = await fetch_skill(entry.source, entry.skill_id)
            skill = await SkillService.create_skill(
                db=db,
                user_id=user.id,
                name=data["name"],
                description=data["description"],
                content=data["content"],
                tags=data["tags"],
                category=data["category"],
                trigger_condition=data["trigger_condition"],
                storage=storage,
                files=data["files"] if data["files"] else None,
            )
            imported.append(SkillOut.from_model(skill).model_dump(mode="json"))
        except SkillsShError as e:
            errors.append({
                "source": entry.source,
                "skill_id": entry.skill_id,
                "error": str(e),
            })
        except Exception as e:
            errors.append({
                "source": entry.source,
                "skill_id": entry.skill_id,
                "error": f"导入失败: {e}",
            })
    await db.commit()
    return {"imported": imported, "errors": errors}


@router.post("/import", response_model=SkillOut, status_code=201)
async def import_skill(
    user: CurrentUser,
    db: SkillDB,
    file: UploadFile = File(...),
) -> dict:
    """Import a skill from a zip file.

    The zip should contain a skill folder structure:
        SKILL.md              ← required
        scripts/              ← optional
        references/           ← optional
        assets/               ← optional

    Can be flat (SKILL.md at root) or nested (skill-name/SKILL.md).
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    if len(data) > MAX_TOTAL_FILES_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"Zip file exceeds 10 MB limit ({len(data)} bytes)",
        )

    # Validate it's a zip
    if data[:4] not in (b"PK\x03\x04", b"PK\x05\x06"):
        raise HTTPException(status_code=400, detail="Not a valid zip file")

    storage = _get_storage()

    # Parse the zip
    try:
        parsed = SkillStorage.parse_skill_zip(data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse zip: {e}")

    metadata = parsed.get("metadata", {})
    content = parsed.get("content", "").strip()
    files_raw = parsed.get("files", [])

    if not content:
        raise HTTPException(status_code=400, detail="SKILL.md is missing or empty")

    name = metadata.get("name", "")
    if not name:
        # Derive name from filename
        name = os.path.splitext(file.filename)[0] if file.filename else "Imported Skill"
    description = metadata.get("description", "")
    tags_raw = metadata.get("tags", [])
    tags = [t for t in tags_raw if isinstance(t, str)] if isinstance(tags_raw, list) else []
    category = metadata.get("category", "general")
    trigger_condition = metadata.get("trigger_condition", "")

    # Classify files by directory
    file_entries: list[dict] = []
    for f in files_raw:
        path = f["path"]
        file_content = f["content"]
        # Determine type from directory
        if path.startswith("scripts/"):
            ftype = "script"
        elif path.startswith("references/"):
            ftype = "reference"
        elif path.startswith("assets/"):
            ftype = "asset"
        else:
            # Unknown directory — treat as asset
            ftype = "asset"
        # Use basename for filename
        fname = path.split("/", 1)[1] if "/" in path else path
        file_entries.append({
            "filename": fname,
            "content": file_content,
            "type": ftype,
            "description": "",
        })

    skill = await SkillService.create_skill(
        db=db,
        user_id=user.id,
        name=name,
        description=description or None,
        content=content,
        tags=tags,
        category=category,
        trigger_condition=trigger_condition or None,
        storage=storage,
        files=file_entries if file_entries else None,
    )
    await db.commit()
    return SkillOut.from_model(skill, user.id).model_dump(mode="json")


@router.post("", response_model=SkillOut, status_code=201)
async def create_skill(
    req: SkillCreate,
    user: CurrentUser,
    db: SkillDB,
) -> dict:
    """Create a new skill."""
    storage = _get_storage()
    skill = await SkillService.create_skill(
        db=db,
        user_id=user.id,
        name=req.name,
        description=req.description,
        content=req.content,
        tags=req.tags,
        category=req.category,
        trigger_condition=req.trigger_condition,
        storage=storage,
        files=[f.entry() for f in req.files],
    )
    await db.commit()
    return SkillOut.from_model(skill, user.id).model_dump(mode="json")


class ArchivedSkillOut(BaseModel):
    id: UUID
    name: str
    version: int
    updated_at: datetime


@router.get("/archive", response_model=list[ArchivedSkillOut])
async def list_archived_skills(user: CurrentUser, db: SkillDB) -> list[dict]:
    """Owner-only exports. Legacy skills cannot be used or shared by guessing a tenant."""
    rows = await db.execute(select(Skill.id, Skill.name, Skill.version, Skill.updated_at)
                            .where(Skill.user_id == user.id, Skill.tenant_id.is_(None))
                            .order_by(Skill.updated_at.desc(), Skill.id))
    return [dict(row) for row in rows.mappings()]


@router.get("/{skill_id}", response_model=SkillOut)
async def get_skill(
    skill_id: UUID,
    user: CurrentUser,
    db: SkillDB,
) -> dict:
    """Get a single skill by ID."""
    skill = await SkillService.get_skill(db, skill_id, user.id, shared=True)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return SkillOut.from_model(skill, user.id).model_dump(mode="json")


@router.put("/{skill_id}", response_model=SkillOut)
async def update_skill(
    skill_id: UUID,
    req: SkillUpdate,
    user: CurrentUser,
    db: SkillDB,
) -> dict:
    """Update a skill. Automatically archives current version."""
    storage = _get_storage()
    skill = await SkillService.update_skill(
        db=db,
        skill_id=skill_id,
        user_id=user.id,
        name=req.name,
        description=req.description,
        content=req.content,
        tags=req.tags,
        category=req.category,
        trigger_condition=req.trigger_condition,
        is_active=req.is_active,
        is_public=req.is_public,
        storage=storage,
        expected_version=req.expected_version,
        file_changes=[f.entry() for f in req.files],
        remove_files=req.remove_files,
    )
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    await db.commit()
    return SkillOut.from_model(skill, user.id).model_dump(mode="json")


@router.delete("/{skill_id}", status_code=204)
async def delete_skill(
    skill_id: UUID,
    user: CurrentUser,
    db: SkillDB,
) -> None:
    """Delete a skill and all its MinIO zips."""
    storage = _get_storage()
    deleted = await SkillService.delete_skill(db, skill_id, user.id, storage=storage)
    if not deleted:
        raise HTTPException(status_code=404, detail="Skill not found")
    await db.commit()


@router.get("/{skill_id}/versions", response_model=list[SkillVersionOut])
async def list_versions(
    skill_id: UUID,
    user: CurrentUser,
    db: SkillDB,
) -> list[dict]:
    """List version history for a skill."""
    versions = await SkillService.list_versions(db, skill_id, user.id)
    if not versions and not await SkillService.get_skill(db, skill_id, user.id):
        raise HTTPException(status_code=404, detail="Skill not found")
    return [
        SkillVersionOut.model_validate(v).model_dump(mode="json")
        for v in versions
    ]


@router.get("/{skill_id}/versions/{version}")
async def get_version(
    skill_id: UUID,
    version: int,
    user: CurrentUser,
    db: SkillDB,
) -> dict:
    """Get a specific version's content."""
    storage = _get_storage()
    content = await SkillService.get_version_content(
        db, skill_id, version, user.id, storage=storage
    )
    if content is None:
        raise HTTPException(status_code=404, detail="Version not found")

    ver = await SkillService.get_version(db, skill_id, version, user.id)
    return {
        "skill_id": str(skill_id),
        "version": version,
        "content": content,
        "snapshot": ver.snapshot if ver else {},
        "created_at": ver.created_at.isoformat() if ver else None,
    }


@router.get("/{skill_id}/download")
async def download_skill(
    skill_id: UUID,
    user: CurrentUser,
    db: SkillDB,
) -> StreamingResponse:
    """Owners may export a current or legacy package. Sharing does not confer export rights."""
    skill = await db.scalar(select(Skill).where(
        Skill.id == skill_id, Skill.user_id == user.id,
        (Skill.tenant_id == user.tenant_id) | Skill.tenant_id.is_(None),
    ))
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    storage = _get_storage()
    if not storage or not skill.object_key:
        if skill.files:
            raise HTTPException(status_code=502, detail="附件存储不可用，无法下载完整技能包")
        if not skill.content:
            raise HTTPException(status_code=404, detail="No content available")
        zip_bytes = SkillStorage.create_skill_zip(
            content=skill.content,
            name=skill.name,
            metadata={
                "description": skill.description or "",
                "tags": skill.tags or [],
                "category": skill.category,
                "trigger_condition": skill.trigger_condition or "",
            },
        )
    else:
        try:
            zip_bytes = storage.download_skill_zip(skill.object_key)
        except Exception:
            raise HTTPException(status_code=502, detail="Failed to download from storage")

    filename = f"{skill.name.replace(' ', '_')}_v{skill.version}.zip"
    disposition = attachment_disposition(filename)
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": disposition},
    )


# ---- File Management Endpoints ----


def _validate_file(filename: str, data: bytes, file_type: str) -> None:
    """Validate a file's name, size, and type."""
    # Check file type
    if file_type not in VALID_FILE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type: '{file_type}'. Must be one of: {', '.join(sorted(VALID_FILE_TYPES))}",
        )
    # Check size
    if len(data) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"File '{filename}' exceeds 1 MB limit ({len(data)} bytes)",
        )
    # Sanitize filename: reject path traversal
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid filename: '{filename}'. Use basename only.",
        )
    # Script files must have valid script extension
    if file_type == "script":
        ext = os.path.splitext(filename)[1].lower()
        if ext not in SCRIPT_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Script files must have one of: {', '.join(sorted(SCRIPT_EXTENSIONS))}. Got: {ext}",
            )


@router.post("/{skill_id}/files", status_code=201)
async def upload_skill_files(
    skill_id: UUID,
    user: CurrentUser,
    db: SkillDB,
    files: list[UploadFile] = File(...),
    file_type: str = Form("script"),
    descriptions: str = Form("[]"),
    expected_version: int = Form(...),
) -> dict:
    """Upload files to an existing skill.

    - files: One or more files to upload
    - file_type: 'script' | 'reference' | 'asset'
    - descriptions: JSON array matching files, e.g. [{"description": "...", "language": "bash"}]
    """
    skill = await SkillService.get_skill(db, skill_id, user.id)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    # Parse descriptions
    try:
        desc_list = json.loads(descriptions)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON in 'descriptions' field")

    if not isinstance(desc_list, list):
        raise HTTPException(status_code=400, detail="'descriptions' must be a JSON array")

    storage = _get_storage()
    if not storage:
        raise HTTPException(status_code=502, detail="Storage unavailable")

    # Read and validate all files
    file_data_list: list[tuple[str, bytes, dict]] = []
    total_size = 0
    for i, f in enumerate(files):
        fname = f.filename or f"file_{i}"
        data = await f.read()
        _validate_file(fname, data, file_type)
        total_size += len(data)
        desc_info = desc_list[i] if i < len(desc_list) else {}
        file_data_list.append((fname, data, desc_info))

    if total_size > MAX_TOTAL_FILES_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"Total file size exceeds 10 MB limit ({total_size} bytes)",
        )

    await SkillService.update_skill(db, skill_id, user.id, storage=storage,
        expected_version=expected_version,
        file_changes=[{"filename": fname, "content": data, "type": file_type,
                       "description": desc.get("description", ""), "language": desc.get("language")}
                      for fname, data, desc in file_data_list], change_summary="上传附件")

    await db.commit()

    # Re-fetch to get updated files
    skill = await SkillService.get_skill(db, skill_id, user.id)
    return {
        "skill_id": str(skill_id),
        "files": skill.files or [],
        "message": f"Uploaded {len(file_data_list)} file(s)",
    }


@router.get("/{skill_id}/files")
async def list_skill_files(
    skill_id: UUID,
    user: CurrentUser,
    db: SkillDB,
) -> list[dict]:
    """List all files in a skill."""
    skill = await SkillService.get_skill(db, skill_id, user.id)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return skill.files or []


@router.delete("/{skill_id}/files/{file_path:path}", status_code=204)
async def delete_skill_file(
    skill_id: UUID,
    file_path: str,
    expected_version: int,
    user: CurrentUser,
    db: SkillDB,
) -> None:
    """Remove a specific file from a skill.

    file_path can be full path (e.g. 'scripts/deploy.sh') or basename (e.g. 'deploy.sh').
    """
    storage = _get_storage()
    skill = await SkillService.remove_file_from_skill(
        db=db,
        skill_id=skill_id,
        user_id=user.id,
        file_path=file_path,
        storage=storage,
        expected_version=expected_version,
    )
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    await db.commit()


@router.get("/{skill_id}/files/{file_path:path}/download")
async def download_skill_file(
    skill_id: UUID,
    file_path: str,
    user: CurrentUser,
    db: SkillDB,
) -> StreamingResponse:
    """Download a specific file from a skill's zip.

    file_path can be full path (e.g. 'scripts/deploy.sh') or just the filename.
    """
    skill = await SkillService.get_skill(db, skill_id, user.id)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    storage = _get_storage()
    if not storage or not skill.object_key:
        raise HTTPException(status_code=404, detail="No storage available")

    try:
        zip_bytes = storage.download_skill_zip(skill.object_key)
    except Exception:
        raise HTTPException(status_code=502, detail="Failed to download from storage")

    all_files = SkillStorage.extract_all_files(zip_bytes)

    # Try exact path match, then try with common prefixes
    target = file_path
    if target not in all_files:
        # Try adding directory prefixes
        for dir_name in ("scripts", "references", "assets"):
            candidate = f"{dir_name}/{file_path}"
            if candidate in all_files:
                target = candidate
                break

    if target not in all_files:
        raise HTTPException(status_code=404, detail=f"File '{file_path}' not found")

    data = all_files[target]
    filename = target.split("/")[-1]
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": attachment_disposition(filename),
        },
    )


@router.get("/{skill_id}/versions/{version}/download")
async def download_skill_version(skill_id: UUID, version: int, user: CurrentUser,
                                 db: SkillDB) -> StreamingResponse:
    ver = await SkillService.get_version(db, skill_id, version, user.id)
    if not ver:
        raise HTTPException(status_code=404, detail="Version not found")
    storage = _get_storage()
    if ver.object_key:
        if not storage:
            raise SkillError("storage_unavailable", "历史附件存储不可用")
        try:
            data = storage.download_skill_zip(ver.object_key)
        except Exception as exc:
            raise SkillError("storage_unavailable", "历史技能包不可读取") from exc
    else:
        snapshot = ver.snapshot or {}
        if snapshot.get("files"):
            raise SkillError("storage_unavailable", "历史附件缺失")
        data = SkillStorage.create_skill_zip(ver.content, snapshot.get("name", "skill"), snapshot)
    return StreamingResponse(io.BytesIO(data), media_type="application/zip",
        headers={"Content-Disposition": attachment_disposition(f"skill_v{version}.zip")})
