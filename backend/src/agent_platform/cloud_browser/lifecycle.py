"""Recover committed browser continuations and reclaim expired browser sessions."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, timedelta
from uuid import UUID

import structlog
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from agent_platform.cloud_browser import manual, service
from agent_platform.cloud_browser.models import (
    CloudBrowserCommand,
    CloudBrowserHandoff,
    CloudBrowserSession,
)
from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError, get_runtime
from agent_platform.core import chat_runs
from agent_platform.db.connection import get_session_factory
from agent_platform.db.models import ChatRun, User

logger = structlog.get_logger(__name__)
INTERVAL_SECONDS = 10


async def _has_uncertain_write(db, row: CloudBrowserSession) -> bool:
    return bool(await db.scalar(select(CloudBrowserCommand.request_id).where(
        CloudBrowserCommand.session_id == row.id, CloudBrowserCommand.run_id == row.run_id,
        CloudBrowserCommand.operation.in_({"interact", "navigate", "tabs"}),
        CloudBrowserCommand.state.in_({"dispatched", "unknown"}),
    ).limit(1)))


async def _maintain_user(app: FastAPI, user_id: UUID, failures: dict[UUID, int]) -> set[UUID]:
    from agent_platform.cloud_browser.chat_integration import start_continuation

    closing: list[tuple[UUID, int, str, str | None]] = []
    pending: list[ChatRun] = []
    uncertain: list[tuple[UUID, UUID, int]] = []
    health_checks: dict[UUID, tuple[int, str | None]] = {}
    node_id = await service.current_node_id()
    async with service.user_db(user_id) as db:
        sessions = (await db.scalars(select(CloudBrowserSession).where(
            CloudBrowserSession.user_id == user_id, CloudBrowserSession.status != "closed",
            CloudBrowserSession.node_id == node_id,
        ))).all()
        for row in sessions:
            if row.status == "closing":
                closing.append((row.id, row.control_epoch, row.reason or "closing", None))
                continue
            if service.expired(row.expires_at):
                closing.append((row.id, row.control_epoch, "expired", None))
                continue
            try:
                await service.validate_access(db, row)
            except HTTPException:
                closing.append((row.id, row.control_epoch, "access_revoked", None))
                continue
            if row.status == "preview":
                run = await db.get(ChatRun, row.run_id) if row.run_id else None
                if run is not None:
                    await chat_runs.expire_run(db, run, skip_locked=True)
                if run is not None and run.stop_requested:
                    closing.append((row.id, row.control_epoch, "user_stopped", "preview"))
                elif run is None or run.status not in {"running", "completed"}:
                    closing.append((row.id, row.control_epoch, "run_finished", "preview"))
                else:
                    health_checks[row.id] = (row.control_epoch, "agent")
                continue
            if not row.run_id:
                if manual.standalone(row) and row.status == "ready" and row.control == "human":
                    health_checks[row.id] = (row.control_epoch, "human")
                continue
            run = await db.get(ChatRun, row.run_id)
            handoff = await db.get(CloudBrowserHandoff, row.handoff_id) if row.handoff_id else None
            if run and row.control == "agent" and handoff and handoff.continuation_run_id == run.id:
                if handoff.start_state == "pending_start":
                    if run.status == "running" and not run.stop_requested:
                        pending.append(run)
                    else:
                        closing.append((row.id, row.control_epoch, "run_finished", row.status))
                    continue
            if row.control == "agent":
                if run:
                    stale = run.heartbeat_at.replace(tzinfo=UTC) < (
                        service.now() - timedelta(seconds=chat_runs.LEASE_SECONDS)
                    )
                    if (
                        row.status == "ready" and run.status in {"running", "interrupted"} and stale
                        and not run.stop_requested and await _has_uncertain_write(db, row)
                    ):
                        uncertain.append((row.id, run.id, row.control_epoch))
                        continue
                    await chat_runs.expire_run(db, run, skip_locked=True)
                if run is None or run.status != "running":
                    closing.append((row.id, row.control_epoch, "run_finished", row.status))
                    continue
            if row.status == "ready" and row.control not in {"pausing", "resuming"}:
                health_checks[row.id] = (row.control_epoch, None)
        # Preserve objects for post-commit continuation startup.
        await db.commit()
    for session_id, epoch, reason, status in closing:
        await service.stop(
            session_id, user_id, reason=reason, check_access=False,
            expected_epoch=epoch, only_if_expired=reason == "expired", expected_status=status,
        )
    for run in pending:
        with suppress(HTTPException):
            await start_continuation(app, run)
    for session_id, run_id, epoch in uncertain:
        try:
            await service.takeover(
                session_id, user_id, f"recovery-{run_id}", epoch, reason="other", requested_by_run=run_id,
                recover_interrupted=True,
            )
        except HTTPException:
            continue
        async with service.user_db(user_id) as db:
            run = await db.get(ChatRun, run_id)
            if run is not None:
                await chat_runs.expire_run(db, run)
                await db.commit()
    for session_id, (epoch, expected_mode) in health_checks.items():
        try:
            async with asyncio.timeout(5):
                state = await get_runtime().health(str(session_id))
                if expected_mode and (
                    state.get("status") != "ready" or state.get("epoch") != epoch
                    or state.get("mode") != expected_mode
                ):
                    raise CloudBrowserRuntimeError("cloud_browser_session_interrupted")
        except (TimeoutError, CloudBrowserRuntimeError):
            failures[session_id] = failures.get(session_id, 0) + 1
            if failures[session_id] >= 3:
                await service.stop(
                    session_id, user_id, reason="node_interrupted", check_access=False, expected_epoch=epoch,
                )
        else:
            failures.pop(session_id, None)
    return set(health_checks)


async def _maintain(app: FastAPI) -> None:
    # Enumerate user IDs and explicitly bind RLS for each user. This also
    # reaches suspended users whose browser processes still need cleanup.
    failures: dict[UUID, int] = {}
    while True:
        try:
            # Resolve once before scanning users so an unavailable node cannot fan out retries.
            await get_runtime().node_id()
            async with get_session_factory()() as db:
                users = (await db.scalars(select(User.id))).all()
            checked: set[UUID] = set()
            for user_id in users:
                try:
                    checked.update(await _maintain_user(app, user_id, failures))
                except Exception as error:
                    logger.warning("cloud_browser_user_maintenance_failed", error_type=type(error).__name__)
            failures = {key: value for key, value in failures.items() if key in checked}
        except Exception as error:
            logger.warning("cloud_browser_maintenance_failed", error_type=type(error).__name__)
        await asyncio.sleep(INTERVAL_SECONDS)


def start_maintenance(app: FastAPI) -> Callable[[], Awaitable[None]]:
    task = asyncio.create_task(_maintain(app), name="cloud-browser-maintenance") if get_runtime().enabled else None

    async def shutdown() -> None:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return shutdown
