"""Tests for cron job scheduler linkage and execution run logging."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from agent_platform.core.execution_scope import bind_execution_scope
from agent_platform.cron_jobs.scheduler import Scheduler
from agent_platform.db.models import (
    DEFAULT_TENANT_ID,
    Agent,
    ChannelConfig,
    CronJob,
    CronJobRun,
    Tenant,
    TenantMembership,
    User,
)
from agent_platform.interface.api import app


@pytest.fixture(autouse=True)
def allow_occurrence_claim(monkeypatch):
    """Run-log tests isolate Redis; real contention is covered in test_cron_claims."""
    monkeypatch.setattr(
        "agent_platform.cron_jobs.claims.OccurrenceClaims.claim",
        AsyncMock(return_value=True),
    )


@pytest_asyncio.fixture
async def cron_client(client: AsyncClient, db_session: AsyncSession, engine):
    """HTTP client with auth bypassed and a real Scheduler on app.state."""
    from agent_platform.auth.dependencies import get_current_user, get_execution_user

    db_session.add(Tenant(id=DEFAULT_TENANT_ID, name="default", slug="default"))
    user = User(
        id=uuid4(),
        username="cron-tester",
        email="cron@test.com",
        password_hash="fake",
        role="admin",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(TenantMembership(user_id=user.id, tenant_id=user.tenant_id))
    await db_session.flush()

    async def override_current_user():
        return user

    scheduler = Scheduler(_factory(engine))
    app.state.scheduler = scheduler
    app.dependency_overrides[get_current_user] = override_current_user
    app.dependency_overrides[get_execution_user] = override_current_user
    try:
        yield client, scheduler, user
    finally:
        app.state.scheduler = None



def _factory(engine):
    return sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _create_job(engine, **kwargs):
    factory = _factory(engine)
    async with factory() as db:
        fields = {
            "user_id": uuid4(),
            "tenant_id": uuid4(),
            "name": "test job",
            "cron_expr": "*/1 * * * *",
            "message": "hello",
            "task_config": {},
            "is_active": True,
        }
        fields.update(kwargs)
        job = CronJob(**fields)
        db.add(job)
        await db.commit()
        return job.id, job


async def _get_runs(factory, job_id):
    async with factory() as db:
        runs = (
            await db.execute(
                select(CronJobRun).where(CronJobRun.job_id == job_id)
            )
        ).scalars().all()
        return runs


async def test_execute_records_run_on_success(engine):
    factory = _factory(engine)
    job_id, saved_job = await _create_job(engine)

    captured = {}

    async def exec_ok(job, db, run_id):
        run = await db.get(CronJobRun, run_id)
        captured["initial_status"] = run.status
        captured["started_at"] = run.started_at
        run.status = "success"
        run.output = "done"
        run.duration_ms = 500
        run.finished_at = datetime.now(UTC)
        await db.commit()

    scheduler = Scheduler(factory, executor=exec_ok)
    await scheduler._execute(job_id, saved_job.schedule_version)

    assert captured["initial_status"] == "running"
    assert captured["started_at"] is not None

    runs = await _get_runs(factory, job_id)
    assert len(runs) == 1
    r = runs[0]
    assert r.status == "success"
    assert r.output == "done"
    assert r.duration_ms == 500
    assert r.finished_at is not None

    # last_run_at should be updated
    async with factory() as db:
        job = await db.get(CronJob, job_id)
        assert job.last_run_at is not None


async def test_execute_marks_run_failed_when_executor_raises(engine):
    factory = _factory(engine)
    job_id, saved_job = await _create_job(engine)

    async def exec_fail(job, db, run_id):
        raise RuntimeError("boom")

    scheduler = Scheduler(factory, executor=exec_fail)
    await scheduler._execute(job_id, saved_job.schedule_version)

    runs = await _get_runs(factory, job_id)
    assert len(runs) == 1
    r = runs[0]
    assert r.status == "failed"
    assert r.error == "boom"
    assert r.finished_at is not None
    assert r.duration_ms is not None


async def test_execute_never_leaves_run_stuck_when_executor_noops(engine):
    """Regression: an executor that returns without finalizing must not leave
    the run stuck at 'running' (e.g. job without message/agent, early return)."""
    factory = _factory(engine)
    job_id, saved_job = await _create_job(engine)

    async def exec_noop(job, db, run_id):
        pass  # forgets to finalize the run record

    scheduler = Scheduler(factory, executor=exec_noop)
    await scheduler._execute(job_id, saved_job.schedule_version)

    runs = await _get_runs(factory, job_id)
    assert len(runs) == 1
    r = runs[0]
    assert r.status == "failed"
    assert "finalizing" in r.error
    assert r.finished_at is not None
    assert r.duration_ms is not None


async def test_one_shot_job_deactivated_after_execution(engine):
    factory = _factory(engine)
    job_id, saved_job = await _create_job(
        engine,
        run_at=datetime.now(UTC) + timedelta(minutes=1),
        cron_expr=None,
    )

    async def exec_ok(job, db, run_id):
        run = await db.get(CronJobRun, run_id)
        run.status = "success"
        await db.commit()

    scheduler = Scheduler(factory, executor=exec_ok)
    await scheduler._execute(job_id, saved_job.schedule_version)

    async with factory() as db:
        job = await db.get(CronJob, job_id)
        assert job.is_active is False


async def test_scheduler_add_update_remove(engine):
    """Routes/handlers call add_job/update_job/remove_job — verify they sync APScheduler."""
    factory = _factory(engine)
    job_id, job = await _create_job(engine)
    scheduler = Scheduler(factory)

    scheduler.add_job(job)
    assert [j.id for j in scheduler._scheduler.get_jobs()] == [str(job_id)]

    job.is_active = False
    scheduler.update_job(job)
    assert scheduler._scheduler.get_jobs() == []

    job.is_active = True
    scheduler.update_job(job)
    assert len(scheduler._scheduler.get_jobs()) == 1

    scheduler.remove_job(job_id)
    assert scheduler._scheduler.get_jobs() == []


async def _create_via_api(client, name="rest job"):
    resp = await client.post(
        "/api/cron-jobs",
        json={
            "name": name,
            "cron_expr": "0 9 * * *",
            "message": "hello",
            "task_config": {},
            "is_active": True,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def test_rest_create_syncs_scheduler(cron_client):
    """Creating a job via REST must register it in the running scheduler."""
    client, scheduler, _ = cron_client
    job_id = await _create_via_api(client)
    scheduled = [j.id for j in scheduler._scheduler.get_jobs()]
    assert job_id in scheduled


async def test_rest_update_pause_removes_from_scheduler(cron_client):
    client, scheduler, _ = cron_client
    job_id = await _create_via_api(client)
    resp = await client.put(f"/api/cron-jobs/{job_id}", json={"is_active": False})
    assert resp.status_code == 200, resp.text
    assert scheduler._scheduler.get_jobs() == []


async def test_rest_delete_unsyncs_scheduler(cron_client):
    client, scheduler, _ = cron_client
    job_id = await _create_via_api(client)
    resp = await client.delete(f"/api/cron-jobs/{job_id}")
    assert resp.status_code == 204, resp.text
    assert scheduler._scheduler.get_jobs() == []


async def test_rest_runs_endpoint(cron_client, db_session: AsyncSession):
    from uuid import UUID

    client, _, user = cron_client
    job_id = await _create_via_api(client)
    job_uuid = UUID(job_id)

    resp = await client.get(f"/api/cron-jobs/{job_id}/runs")
    assert resp.status_code == 200
    assert resp.json()["total"] == 0

    # a run for a DIFFERENT job is filtered out
    other = CronJobRun(
        job_id=uuid4(),
        user_id=user.id,
        status="failed",
        error="boom",
    )
    db_session.add(other)
    await db_session.flush()

    # a run for THIS job shows up
    run = CronJobRun(
        job_id=job_uuid,
        user_id=user.id,
        status="success",
        output="ok",
    )
    db_session.add(run)
    await db_session.flush()

    resp2 = await client.get(f"/api/cron-jobs/{job_id}/runs")
    assert resp2.status_code == 200
    assert resp2.json()["total"] == 1
    assert resp2.json()["items"][0]["status"] == "success"
    assert resp2.json()["items"][0]["output"] == "ok"


async def test_rest_all_runs_endpoint(cron_client, db_session: AsyncSession):
    """GET /api/cron-jobs/runs lists runs across jobs with filters + job_name."""
    from uuid import UUID

    client, _, user = cron_client
    job_id = await _create_via_api(client)
    job_uuid = UUID(job_id)

    # no runs yet
    resp = await client.get("/api/cron-jobs/runs")
    assert resp.status_code == 200
    assert resp.json()["total"] == 0

    run1 = CronJobRun(job_id=job_uuid, user_id=user.id, status="success", output="ok")
    run2 = CronJobRun(job_id=job_uuid, user_id=user.id, status="failed", error="boom")
    db_session.add_all([run1, run2])
    await db_session.flush()

    # all runs listed, job_name resolved from the joined job row
    resp = await client.get("/api/cron-jobs/runs")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    assert {i["status"] for i in data["items"]} == {"success", "failed"}
    assert all(i["job_name"] for i in data["items"])

    # status filter
    resp = await client.get("/api/cron-jobs/runs", params={"status": "failed"})
    assert resp.status_code == 200
    assert resp.json()["total"] == 1
    assert resp.json()["items"][0]["status"] == "failed"

    # job_id filter
    resp = await client.get("/api/cron-jobs/runs", params={"job_id": job_id})
    assert resp.json()["total"] == 2

    # job_id filter for a job outside the tenant -> 404
    resp = await client.get("/api/cron-jobs/runs", params={"job_id": str(uuid4())})
    assert resp.status_code == 404

    # a run whose job was deleted still shows up, with job_name = null
    orphan = CronJobRun(job_id=uuid4(), user_id=user.id, status="success", output="orphan")
    db_session.add(orphan)
    await db_session.flush()
    resp = await client.get("/api/cron-jobs/runs")
    assert resp.json()["total"] == 3
    orphan_item = next(i for i in resp.json()["items"] if i["id"] == str(orphan.id))
    assert orphan_item["job_name"] is None


async def test_rest_manual_run_now(cron_client, db_session: AsyncSession):
    """POST /api/cron-jobs/{job_id}/run triggers one run through the same pipeline.

    Covers: manual run of a *paused* job still executes, creates a run record,
    and finalizes it via the registered executor (same as scheduler trigger).
    """
    client, scheduler, _user = cron_client
    job_id = await _create_via_api(client)

    # pause the job first — manual run must still work on a paused job
    resp = await client.put(f"/api/cron-jobs/{job_id}", json={"is_active": False})
    assert resp.status_code == 200, resp.text

    captured: dict = {}

    async def fake_executor(job, db, run_id):
        run = await db.get(CronJobRun, run_id)
        run.status = "success"
        run.output = "manual run output"
        await db.commit()
        captured["run_id"] = run_id

    scheduler.set_executor(fake_executor)

    resp = await client.post(f"/api/cron-jobs/{job_id}/run")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True}

    runs_resp = await client.get(f"/api/cron-jobs/{job_id}/runs")
    data = runs_resp.json()
    assert data["total"] == 1
    assert data["items"][0]["status"] == "success"
    assert data["items"][0]["output"] == "manual run output"
    assert data["items"][0]["id"] == str(captured["run_id"])

    # job remains paused (manual run must not change is_active)
    job_resp = await client.get(f"/api/cron-jobs/{job_id}")
    assert job_resp.json()["is_active"] is False


# ---- Tenant isolation ----

async def test_cron_job_tenant_isolation(client, db_session: AsyncSession):
    """A user must not see or manage a cron job belonging to another tenant."""
    from agent_platform.auth.dependencies import get_current_user, get_execution_user

    tenant_a = Tenant(name="tenant-a", slug="cron-iso-a")
    tenant_b = Tenant(name="tenant-b", slug="cron-iso-b")
    db_session.add_all([tenant_a, tenant_b])
    await db_session.flush()

    user_a = User(
        id=uuid4(), username="cron-iso-user-a", email="a@test.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant_a.id,
    )
    user_b = User(
        id=uuid4(), username="cron-iso-user-b", email="b@test.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant_b.id,
    )
    db_session.add_all([user_a, user_b,
                        TenantMembership(user_id=user_a.id, tenant_id=tenant_a.id),
                        TenantMembership(user_id=user_b.id, tenant_id=tenant_b.id)])
    await db_session.flush()

    async def act_as(user):
        async def override_current_user():
            return user
        app.dependency_overrides[get_current_user] = override_current_user
        app.dependency_overrides[get_execution_user] = override_current_user

    # user A creates a job in tenant A
    await act_as(user_a)
    resp = await client.post(
        "/api/cron-jobs",
        json={"name": "tenant-a job", "cron_expr": "0 9 * * *", "message": "hi", "task_config": {}},
    )
    assert resp.status_code == 201, resp.text
    job_id = resp.json()["id"]

    # user B cannot fetch, update, delete, or see the job
    await act_as(user_b)
    assert (await client.get(f"/api/cron-jobs/{job_id}")).status_code == 404
    resp = await client.put(f"/api/cron-jobs/{job_id}", json={"name": "hijack"})
    assert resp.status_code == 404
    assert (await client.delete(f"/api/cron-jobs/{job_id}")).status_code == 404
    assert (await client.get(f"/api/cron-jobs/{job_id}/runs")).status_code == 404

    resp = await client.get("/api/cron-jobs")
    assert resp.status_code == 200
    assert job_id not in [j["id"] for j in resp.json()["items"]]

    # job still exists for tenant A
    await act_as(user_a)
    resp = await client.get(f"/api/cron-jobs/{job_id}")
    assert resp.status_code == 200
    assert resp.json()["id"] == job_id


# ---- Tool handler tenant isolation (agent auto-created cron jobs) ----
# The `create_cron_job` / `list_cron_jobs` / `delete_cron_job` tools run through
# cron_jobs.handlers, which resolve tenant_id from the invoking user. Patch the
# module-level session factory so handlers hit the test DB instead of the
# configured remote DB.


def _test_factory(engine):
    return sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def test_handler_create_cron_job_sets_tenant_id(engine, db_session, monkeypatch):
    from agent_platform.cron_jobs.handlers import handle_create_cron_job

    tenant = Tenant(name="handler-tenant", slug="cron-handler-create")
    db_session.add(tenant)
    await db_session.flush()
    user = User(
        id=uuid4(), username="handler-user", email="h@test.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant.id,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(TenantMembership(user_id=user.id, tenant_id=user.tenant_id))
    await db_session.flush()
    await db_session.commit()

    factory = _test_factory(engine)
    monkeypatch.setattr(
        "agent_platform.cron_jobs.handlers.get_session_factory",
        lambda: factory,
    )

    with bind_execution_scope(user.id, tenant.id):
        resp = await handle_create_cron_job(
            {"name": "auto job", "cron_expr": "0 8 * * *", "message": "hello"},
            str(user.id),
            "session-x",
        )
    assert "successfully" in resp

    async with factory() as db:
        job = (
            await db.execute(select(CronJob).where(CronJob.name == "auto job"))
        ).scalar_one()
        assert job.user_id == user.id
        assert job.tenant_id == tenant.id


async def test_handler_create_cron_job_derives_tenant_from_agent(
    engine, db_session, monkeypatch
):
    """回归：显式传 agent_id 时，任务租户取自该智能体的租户，而非默认租户。

    曾出现创建路径漏传 tenant_id、静默回退到默认租户导致任务在管理页不可见。
    """
    from agent_platform.cron_jobs.handlers import handle_create_cron_job

    tenant = Tenant(name="handler-agent-tenant", slug="cron-handler-agent")
    db_session.add(tenant)
    await db_session.flush()
    agent = Agent(
        id=uuid4(), name="agent-in-tenant", tenant_id=tenant.id,
        created_by=uuid4(),
    )
    db_session.add(agent)
    await db_session.flush()
    user = User(
        id=uuid4(), username="handler-agent-user", email="h-agent@test.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant.id,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(TenantMembership(user_id=user.id, tenant_id=user.tenant_id))
    await db_session.flush()
    await db_session.commit()

    factory = _test_factory(engine)
    monkeypatch.setattr(
        "agent_platform.cron_jobs.handlers.get_session_factory",
        lambda: factory,
    )

    with bind_execution_scope(user.id, tenant.id):
        resp = await handle_create_cron_job(
            {
                "name": "agent tenant job",
                "cron_expr": "0 8 * * *",
                "message": "hello",
                "agent_id": str(agent.id),
            },
            str(user.id),
            "session-x",
        )
    assert "successfully" in resp

    async with factory() as db:
        job = (
            await db.execute(select(CronJob).where(CronJob.name == "agent tenant job"))
        ).scalar_one()
        assert job.agent_id == agent.id
        assert job.tenant_id == tenant.id
        assert job.tenant_id != DEFAULT_TENANT_ID


async def test_handler_create_cron_job_autobinds_channel(engine, db_session, monkeypatch):
    """渠道会话中创建任务且未显式传 channel_id 时，自动绑定当前渠道。"""
    from types import SimpleNamespace

    from agent_platform.channels.file_send import (
        ChannelSendContext,
        current_channel_send_ctx,
    )
    from agent_platform.cron_jobs.handlers import handle_create_cron_job

    tenant = Tenant(name="handler-tenant-ch", slug="cron-handler-ch")
    db_session.add(tenant)
    await db_session.flush()
    user = User(
        id=uuid4(), username="handler-user-ch", email="h-ch@test.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant.id,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(TenantMembership(user_id=user.id, tenant_id=user.tenant_id))
    await db_session.flush()
    await db_session.commit()

    factory = _test_factory(engine)
    monkeypatch.setattr(
        "agent_platform.cron_jobs.handlers.get_session_factory",
        lambda: factory,
    )

    channel_id = uuid4()
    await _add_channel(db_session, channel_id, tenant.id, user.id)
    token = current_channel_send_ctx.set(
        ChannelSendContext(
            adapter=SimpleNamespace(channel_id=channel_id),
            event=SimpleNamespace(),
        )
    )
    try:
        with bind_execution_scope(user.id, tenant.id):
            resp = await handle_create_cron_job(
                {"name": "channel job", "cron_expr": "0 8 * * *", "message": "hi"},
                str(user.id),
                "session-x",
            )
    finally:
        current_channel_send_ctx.reset(token)
    assert "successfully" in resp

    async with factory() as db:
        job = (
            await db.execute(select(CronJob).where(CronJob.name == "channel job"))
        ).scalar_one()
        assert job.channel_id == channel_id


async def test_handler_create_cron_job_explicit_channel_wins(engine, db_session, monkeypatch):
    """显式传入 channel_id 时不被渠道上下文覆盖。"""
    from types import SimpleNamespace

    from agent_platform.channels.file_send import (
        ChannelSendContext,
        current_channel_send_ctx,
    )
    from agent_platform.cron_jobs.handlers import handle_create_cron_job

    tenant = Tenant(name="handler-tenant-ch2", slug="cron-handler-ch2")
    db_session.add(tenant)
    await db_session.flush()
    user = User(
        id=uuid4(), username="handler-user-ch2", email="h-ch2@test.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant.id,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(TenantMembership(user_id=user.id, tenant_id=user.tenant_id))
    await db_session.flush()
    await db_session.commit()

    factory = _test_factory(engine)
    monkeypatch.setattr(
        "agent_platform.cron_jobs.handlers.get_session_factory",
        lambda: factory,
    )

    explicit_id, ctx_id = uuid4(), uuid4()
    await _add_channel(db_session, explicit_id, tenant.id, user.id)
    token = current_channel_send_ctx.set(
        ChannelSendContext(
            adapter=SimpleNamespace(channel_id=ctx_id),
            event=SimpleNamespace(),
        )
    )
    try:
        with bind_execution_scope(user.id, tenant.id):
            resp = await handle_create_cron_job(
                {
                    "name": "explicit channel job",
                    "cron_expr": "0 8 * * *",
                    "message": "hi",
                    "channel_id": str(explicit_id),
                },
                str(user.id),
                "session-x",
            )
    finally:
        current_channel_send_ctx.reset(token)
    assert "successfully" in resp

    async with factory() as db:
        job = (
            await db.execute(
                select(CronJob).where(CronJob.name == "explicit channel job")
            )
        ).scalar_one()
        assert job.channel_id == explicit_id


async def test_handler_list_cron_jobs_scoped_to_tenant(engine, db_session, monkeypatch):
    from agent_platform.cron_jobs.handlers import handle_list_cron_jobs

    tenant_a = Tenant(name="ta", slug="cron-handler-list-a")
    tenant_b = Tenant(name="tb", slug="cron-handler-list-b")
    db_session.add_all([tenant_a, tenant_b])
    await db_session.flush()
    user_a = User(
        id=uuid4(), username="cron-h-u-a", email="a@t.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant_a.id,
    )
    user_b = User(
        id=uuid4(), username="cron-h-u-b", email="b@t.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant_b.id,
    )
    db_session.add_all([user_a, user_b,
                        TenantMembership(user_id=user_a.id, tenant_id=tenant_a.id),
                        TenantMembership(user_id=user_b.id, tenant_id=tenant_b.id)])
    await db_session.flush()
    await db_session.commit()

    factory = _test_factory(engine)
    monkeypatch.setattr(
        "agent_platform.cron_jobs.handlers.get_session_factory",
        lambda: factory,
    )
    async with factory() as db:
        db.add_all([
            CronJob(
                tenant_id=tenant_a.id, user_id=user_a.id, name="job-a",
                cron_expr="0 9 * * *", task_config={}, is_active=True,
            ),
            CronJob(
                tenant_id=tenant_b.id, user_id=user_b.id, name="job-b",
                cron_expr="0 9 * * *", task_config={}, is_active=True,
            ),
        ])
        await db.commit()

    resp = await handle_list_cron_jobs({}, str(user_a.id), "s")
    assert "job-a" in resp
    assert "job-b" not in resp


async def test_handler_delete_cron_job_scoped_to_tenant(engine, db_session, monkeypatch):
    from agent_platform.cron_jobs.handlers import handle_delete_cron_job

    tenant_a = Tenant(name="ta", slug="cron-handler-del-a")
    tenant_b = Tenant(name="tb", slug="cron-handler-del-b")
    db_session.add_all([tenant_a, tenant_b])
    await db_session.flush()
    user_a = User(
        id=uuid4(), username="cron-h-d-a", email="a@t.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant_a.id,
    )
    user_b = User(
        id=uuid4(), username="cron-h-d-b", email="b@t.com",
        password_hash="x", role="admin", is_active=True, tenant_id=tenant_b.id,
    )
    db_session.add_all([user_a, user_b,
                        TenantMembership(user_id=user_a.id, tenant_id=tenant_a.id),
                        TenantMembership(user_id=user_b.id, tenant_id=tenant_b.id)])
    await db_session.flush()
    await db_session.commit()

    factory = _test_factory(engine)
    monkeypatch.setattr(
        "agent_platform.cron_jobs.handlers.get_session_factory",
        lambda: factory,
    )
    async with factory() as db:
        job_a = CronJob(
            tenant_id=tenant_a.id, user_id=user_a.id, name="job-a",
            cron_expr="0 9 * * *", task_config={}, is_active=True,
        )
        job_b = CronJob(
            tenant_id=tenant_b.id, user_id=user_b.id, name="job-b",
            cron_expr="0 9 * * *", task_config={}, is_active=True,
        )
        db.add_all([job_a, job_b])
        await db.commit()
        job_a_id, job_b_id = job_a.id, job_b.id

    # cross-tenant delete must fail; own-tenant delete must succeed
    resp = await handle_delete_cron_job({"job_id": str(job_b_id)}, str(user_a.id), "s")
    assert "not found" in resp
    resp = await handle_delete_cron_job({"job_id": str(job_a_id)}, str(user_a.id), "s")
    assert "deleted" in resp

    async with factory() as db:
        remaining = (
            await db.execute(select(CronJob).where(CronJob.name == "job-b"))
        ).scalar_one_or_none()
        assert remaining is not None


async def _add_channel(db, channel_id, tenant_id, uid):
    from agent_platform.db.models import ChannelBinding
    db.add(ChannelBinding(channel_id=channel_id, tenant_id=tenant_id, external_id="recipient", user_id=uid))
    db.add(ChannelConfig(id=channel_id, tenant_id=tenant_id, agent_id=uuid4(), name="test",
                         app_id="test", app_secret_encrypted="test", mode="webhook",
                         status="enabled", channel_key=str(channel_id), created_by=uid))
    await db.commit()


async def test_rest_model_override_create_update_clear(cron_client, db_session):
    from agent_platform.db.models import LLMModel, LLMProvider

    client, _, user = cron_client
    provider = LLMProvider(id=uuid4(), tenant_id=user.tenant_id, name="models", provider_type="openai")
    models = [LLMModel(id=uuid4(), tenant_id=user.tenant_id, provider_id=provider.id,
                       name=name, model_name=name) for name in ("first", "second")]
    db_session.add_all([provider, *models])
    await db_session.commit()
    payload = {"name": "model override", "cron_expr": "0 9 * * *",
               "model_id": str(models[0].id), "request_id": str(uuid4())}
    created = await client.post("/api/cron-jobs", json=payload)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert created.json()["model_id"] == str(models[0].id)
    retry = await client.post("/api/cron-jobs", json=payload)
    assert retry.json()["id"] == job_id
    conflict = await client.post("/api/cron-jobs", json={**payload, "model_id": str(models[1].id)})
    assert conflict.status_code == 409
    url = f"/api/cron-jobs/{job_id}"
    renamed = await client.put(url, json={"name": "renamed"})
    assert renamed.json()["model_id"] == str(models[0].id)
    updated = await client.put(url, json={"model_id": str(models[1].id)})
    assert updated.status_code == 200, updated.text
    assert updated.json()["model_id"] == str(models[1].id)
    assert (await client.get(url)).json()["model_id"] == str(models[1].id)
    listing = await client.get("/api/cron-jobs")
    assert listing.json()["items"][0]["model_id"] == str(models[1].id)
    cleared = await client.put(url, json={"model_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["model_id"] is None


@pytest.mark.parametrize("unavailable", ["missing", "tenant", "inactive", "provider_inactive", "provider_tenant", "provider_missing"])
async def test_rest_rejects_unavailable_model(cron_client, db_session, unavailable):
    from agent_platform.db.models import LLMModel, LLMProvider

    client, _, user = cron_client
    other_tenant = Tenant(id=uuid4(), name="other", slug=str(uuid4()))
    provider = LLMProvider(id=uuid4(), tenant_id=user.tenant_id, name="models", provider_type="openai")
    model = LLMModel(id=uuid4(), tenant_id=user.tenant_id, provider_id=provider.id,
                     name="model", model_name="model")
    if unavailable == "tenant":
        model.tenant_id = other_tenant.id
    elif unavailable == "inactive":
        model.is_active = False
    elif unavailable == "provider_inactive":
        provider.is_active = False
    elif unavailable == "provider_tenant":
        provider.tenant_id = other_tenant.id
    elif unavailable == "provider_missing":
        model.provider_id = uuid4()
    db_session.add_all([other_tenant, provider, model])
    await db_session.commit()
    model_id = str(uuid4() if unavailable == "missing" else model.id)
    payload = {"name": "unavailable", "cron_expr": "0 9 * * *", "model_id": model_id}
    rejected = await client.post("/api/cron-jobs", json=payload)
    assert rejected.status_code == 422, rejected.text
    assert "执行模型" in rejected.json()["detail"]
    job_id = await _create_via_api(client)
    rejected = await client.put(f"/api/cron-jobs/{job_id}", json={"model_id": model_id})
    assert rejected.status_code == 422, rejected.text
    assert (await client.get(f"/api/cron-jobs/{job_id}")).json()["model_id"] is None


async def test_model_migration_preserves_existing_jobs(db_session, engine):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    migration = runpy.run_path(str(Path(__file__).resolve().parents[1]
                                  / "alembic/versions/b4d5e6f7a8b9_cron_job_model_override.py"))
    ids = {name: uuid4() for name in ("id", "tenant_id", "user_id")}

    def verify(conn):
        with Operations.context(MigrationContext.configure(conn)):
            migration["downgrade"]()
            conn.execute(text(
                "INSERT INTO cron_jobs (id, tenant_id, user_id, name, task_config, cron_expr, is_active, created_at) "
                "VALUES (:id, :tenant_id, :user_id, 'existing job', '{}', '0 9 * * *', true, now())"
            ), ids)
            migration["upgrade"]()
            migration["upgrade"]()
        row = conn.execute(text("SELECT * FROM cron_jobs WHERE id=:id"), ids).mappings().one()
        assert row["model_id"] is None
        assert row["name"] == "existing job"
        assert row["tenant_id"] == ids["tenant_id"]
        assert row["cron_expr"] == "0 9 * * *"

    async with engine.begin() as conn:
        await conn.run_sync(verify)
