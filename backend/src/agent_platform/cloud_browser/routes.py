"""Owner-scoped REST API for cloud browser reservations and control."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import ExecutionUser
from agent_platform.cloud_browser import manual, service
from agent_platform.db.connection import get_db

router = APIRouter(prefix="/api/cloud-browser", tags=["cloud-browser"])
Database = Annotated[AsyncSession, Depends(get_db)]
Origins = Annotated[
    list[Annotated[str, StringConstraints(min_length=1, max_length=2048)]],
    Field(max_length=10),
]


class CreateSession(BaseModel):
    chat_session_id: UUID
    request_id: UUID
    origins: Origins = Field(default_factory=lambda: ["*"])
    profile_id: UUID | None = None


class AddOrigins(BaseModel):
    origins: Origins


class ControlRequest(BaseModel):
    request_id: UUID
    expected_epoch: int = Field(ge=1)


class ReturnRequest(ControlRequest):
    result_reviewed: bool = False


@router.post("/sessions")
async def create_session(body: CreateSession, user: ExecutionUser, db: Database) -> dict:
    session = await service.reserve(db, user.id, body.chat_session_id, body.request_id, body.origins, body.profile_id)
    return await service.describe(db, session)


class OpenBrowser(BaseModel):
    request_id: UUID


@router.post("/chats/{chat_id}/open")
async def open_browser(chat_id: UUID, body: OpenBrowser, user: ExecutionUser, db: Database) -> dict:
    return await manual.open_browser(db, chat_id, user.id, body.request_id)


@router.get("/chats/{chat_id}/session")
async def current_session(chat_id: UUID, user: ExecutionUser, db: Database) -> dict | None:
    return await service.current(db, chat_id, user.id)


@router.post("/sessions/{session_id}/origins")
async def update_origins(session_id: UUID, body: AddOrigins, user: ExecutionUser) -> dict:
    return await service.extend_origins(session_id, user.id, body.origins)


@router.post("/sessions/{session_id}/takeover")
async def take_control(session_id: UUID, body: ControlRequest, user: ExecutionUser) -> dict:
    return await service.takeover(session_id, user.id, str(body.request_id), body.expected_epoch)


@router.post("/sessions/{session_id}/handoffs/{handoff_id}/return")
async def resume_agent(
    session_id: UUID, handoff_id: UUID, body: ReturnRequest, request: Request, user: ExecutionUser,
) -> dict:
    return await service.return_control(
        request, session_id, user.id, handoff_id, str(body.request_id), body.expected_epoch,
        result_reviewed=body.result_reviewed,
    )


@router.post("/sessions/{session_id}/stop")
async def stop_session(session_id: UUID, user: ExecutionUser) -> dict:
    return await service.stop(session_id, user.id)
