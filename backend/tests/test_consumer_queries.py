"""Exercise consumer requests with real authentication and PostgreSQL."""

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, update

from agent_platform.auth.jwt_handler import create_access_token
from agent_platform.core.session_access import visible_sessions
from agent_platform.db.connection import get_engine
from agent_platform.db.models import (
    Agent,
    BrowserGrant,
    CronJob,
    CronJobRun,
    Session,
    Tenant,
    TenantMembership,
    User,
    Workspace,
)
from agent_platform.interface.api import app

pytestmark = pytest.mark.postgres


@pytest.fixture
async def owner(db_session):
    uid, tid, aid = uuid4(), uuid4(), uuid4()
    db_session.add_all([
        Tenant(id=tid, name="Consumer", slug=tid.hex),
        User(id=uid, tenant_id=tid, username=uid.hex, email=f"{uid}@test.invalid", password_hash="x"),
        TenantMembership(user_id=uid, tenant_id=tid),
        Agent(id=aid, created_by=uid, tenant_id=tid, name="Agent", system_prompt="private" * 2000,
              enabled_tools=["local_browser_open", "cloud_browser_open"]),
        Workspace(user_id=uid, tenant_id=tid, name="Default", slug="default", is_default=True),
    ])
    await db_session.commit()
    return uid, tid, aid


@pytest.fixture
async def consumer(owner):
    uid, tid, _ = owner
    headers = {
        "Authorization": f"Bearer {create_access_token(uid, 'user')}",
        "X-Expected-User-ID": str(uid),
        "X-Expected-Tenant-ID": str(tid),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        yield client


@pytest.fixture
def statements():
    queries = []
    engine = get_engine().sync_engine

    def capture(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def test_consumer_query_counts_and_projections(owner, consumer, statements, monkeypatch):
    _, _, aid = owner
    monkeypatch.setenv("CLOUD_BROWSER_ENABLED", "true")
    for path in ("/api/portal/agents", f"/api/portal/agents/{aid}"):
        statements.clear()
        response = await consumer.get(path)
        assert response.status_code == 200
        assert response.headers["server-timing"].startswith("app;dur=")
        data = response.json()
        agent = data[0] if isinstance(data, list) else data
        assert agent["local_browser_enabled"] and agent["cloud_browser_enabled"]
        assert "enabled_tools" not in agent
        assert 0 < len(statements) <= 3
        assert "system_prompt" not in " ".join(statements)

    statements.clear()
    created = await consumer.post("/api/sessions", json={"agent_id": str(aid)})
    assert created.status_code == 201
    sid = created.json()["id"]
    assert len(statements) <= 5
    assert not any("knowledge_bases" in sql or "system_prompt" in sql for sql in statements)

    for path, budget in (
        ("/api/sessions?source=chat&pinned_first=true&limit=30", 3),
        (f"/api/sessions/{sid}?message_limit=40", 4),
        (f"/api/chat/sessions/{sid}/run", 4),
        ("/api/settings/tenants", 2),
        ("/api/settings/profile", 2),
    ):
        statements.clear()
        response = await consumer.get(path)
        assert response.status_code == 200
        assert 0 < len(statements) <= budget, (path, statements)
        if "pinned_first" in path:
            assert response.json()[0]["id"] == sid
            assert "context_summary" not in " ".join(statements)


async def test_session_visibility_before_pagination(owner, db_session, consumer):
    uid, tid, aid = owner
    other, hidden = uuid4(), uuid4()
    db_session.add(Agent(id=hidden, created_by=other, tenant_id=tid, name="Private", visibility="private"))
    rows = [
        Session(title="legacy", user_id=uid, agent_id=aid),
        Session(title="unbound", user_id=uid, tenant_id=tid),
        Session(title="archive", user_id=uid),
        Session(title="other", user_id=other, tenant_id=tid, agent_id=aid),
        Session(title="mismatch", user_id=uid, tenant_id=uuid4(), agent_id=aid),
        Session(title="hidden", user_id=uid, tenant_id=tid, agent_id=hidden, is_pinned=True),
        Session(title="private", user_id=uid, tenant_id=tid, agent_id=aid, browser_private=True),
    ]
    db_session.add_all(rows)
    await db_session.commit()

    async def names(allow_private=True):
        query = visible_sessions(uid, tid, allow_private=allow_private)
        return {s.title for s in await db_session.scalars(query)}

    assert await names() == {"legacy", "unbound"}
    page = await consumer.get("/api/sessions?pinned_first=true&limit=2")
    assert {s["title"] for s in page.json()} == {"legacy", "unbound"}
    assert (await consumer.post("/api/sessions", json={"agent_id": str(hidden)})).status_code == 404

    for tenant_id, visible in ((tid, True), (uuid4(), False)):
        db_session.add(BrowserGrant(tenant_id=tenant_id, user_id=uid, agent_id=aid,
                                    chat_session_id=rows[-1].id, device_id=uuid4(), origins=["*"]))
        await db_session.flush()
        assert ("private" in await names()) is visible
        assert "private" not in await names(False)


async def test_owner_page_count_including_offset_past_end(owner, consumer, db_session, statements):
    uid, tid, _ = owner
    for actor, tenant in ((uid, tid), (uid, tid), (uuid4(), tid), (uid, uuid4())):
        job_id = uuid4()
        db_session.add_all([
            CronJob(id=job_id, name="task", user_id=actor, tenant_id=tenant),
            CronJobRun(job_id=job_id, user_id=actor, tenant_id=tenant, status="success"),
        ])
    await db_session.commit()
    for path in ("/api/cron-jobs", "/api/cron-jobs/runs"):
        ids = set()
        for offset in (0, 1, 2):
            statements.clear()
            response = await consumer.get(path, params={"limit": 1, "offset": offset})
            assert response.status_code == 200
            page = response.json()
            assert page["total"] == 2
            assert len(page["items"]) == (1 if offset < 2 else 0)
            ids.update(row["id"] for row in page["items"])
            assert len(statements) <= (3 if offset < 2 else 4)
        assert len(ids) == 2


async def test_next_request_rechecks_membership_and_credentials(owner, consumer, db_session):
    uid, tid, _ = owner
    assert (await consumer.get("/api/cron-jobs")).status_code == 200
    await db_session.execute(delete(TenantMembership).where(
        TenantMembership.tenant_id == tid, TenantMembership.user_id == uid,
    ))
    await db_session.commit()
    assert (await consumer.get("/api/cron-jobs")).status_code == 403
    assert (await consumer.get("/api/portal/agents")).status_code == 403
    assert (await consumer.get("/api/settings/tenants")).status_code == 200
    await db_session.execute(update(User).where(User.id == uid).values(credential_version=1))
    await db_session.commit()
    assert (await consumer.get("/api/settings/tenants")).status_code == 401


async def test_room_members_are_batched_and_snapshots_stay_private(
    owner, consumer, db_session, statements, monkeypatch,
):
    from agent_platform.interface.routes import rooms

    uid, tid, aid = owner
    ids = [uuid4() for _ in range(4)] + [aid]
    db_session.add_all(
        Agent(id=agent_id, created_by=uid, tenant_id=tid, name=f"Member {index}", system_prompt="private")
        for index, agent_id in enumerate(ids[:-1])
    )
    await db_session.commit()
    requested = list(map(str, ids))
    response = await consumer.post("/api/rooms", json={"goal": "Review", "agent_ids": requested})
    assert response.status_code == 201
    room = response.json()
    assert [m["agent_id"] for m in room["members"]] == requested
    assert room["default_member_id"] == room["members"][0]["id"]
    assert sum("FROM agents" in sql for sql in statements) == 1
    assert "system_prompt" not in " ".join(statements)

    await db_session.execute(update(Agent).where(Agent.id == aid).values(is_active=False))
    await db_session.commit()
    path = f"/api/rooms/{room['id']}"
    monkeypatch.setattr(rooms, "start_run", lambda *args: None)
    statements.clear()
    response = await consumer.post(f"{path}/runs", json={
        "request_id": str(uuid4()), "message": "Review", "mode": "all",
    })
    assert response.status_code == 202
    assert sum("FROM agents" in sql for sql in statements) == 1
    assert "system_prompt" not in " ".join(statements)

    statements.clear()
    detail = await consumer.get(path)
    assert detail.status_code == 200
    assert [m["available"] for m in detail.json()["members"]] == [True] * 4 + [False]
    assert [t["member_id"] for t in detail.json()["tasks"]] == [m["id"] for m in room["members"][:-1]]
    assert "chat_room_tasks.context_snapshot" not in " ".join(statements)
    assert "chat_room_runs.input" not in " ".join(statements)
