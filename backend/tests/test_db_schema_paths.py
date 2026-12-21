"""Real PostgreSQL checks for new, upgraded and legacy-bootstrap schemas."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agent_platform.db.connection import _local_alembic_heads
from agent_platform.db.models import Base
from agent_platform.db.schema import database_schema_state
from alembic import command

pytestmark = pytest.mark.postgres
PREVIOUS_HEAD = "b4d5e6f7a8b9"
RLS_TABLES = (
    "chat_runs",
    "chat_run_events",
    "memory_changes",
    "memory_versions",
    "memory_organize_plans",
    "cloud_browser_sessions",
    "cloud_browser_run_grants",
    "cloud_browser_commands",
    "cloud_browser_handoffs",
    "cloud_browser_profiles",
)


def migrate(connection, revision="head"):
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    config.attributes["connection"] = connection
    command.upgrade(config, revision)


async def create_schema(conn, prefix):
    schema = f"{prefix}_{uuid4().hex}"
    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
    return schema


async def bootstrap_snapshot(conn):
    # Simulate the previous known bootstrap head, including its missing RLS.
    await conn.run_sync(Base.metadata.create_all)
    await conn.execute(text("DROP TABLE dataset_grants"))
    await conn.execute(text("DROP TABLE tenant_usage_daily"))
    # The historical bootstrap predates node ownership and tenant-scoped roles.
    for table, fields in {
        "cloud_browser_sessions": ["node_id"],
        "tenant_memberships": ["role"],
        "tenants": ["active_job_limit", "monthly_token_limit", "agent_api_enabled"],
        "pet_packages": ["is_suspended"],
        "skills": ["is_suspended", "tenant_id"],
        "sessions": ["tenant_id"],
        "workspaces": ["tenant_id"],
        "cron_jobs": ["is_suspended", "channel_binding_id"],
        "agents": ["is_suspended", "tenant_owned"],
        "knowledge_bases": ["is_suspended", "tenant_owned"],
        "graph_knowledge_bases": ["is_suspended", "tenant_owned"],
        "channel_configs": ["is_suspended", "tenant_owned", "visibility"],
        "mcp_servers": ["is_suspended", "tenant_owned", "visibility", "created_by"],
        "remote_tools": ["is_suspended", "tenant_owned", "visibility", "created_by", "configured_name"],
    }.items():
        for field in fields:
            await conn.execute(text(f'ALTER TABLE "{table}" DROP COLUMN "{field}"'))
    await conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
    await conn.execute(text("INSERT INTO alembic_version VALUES (:head)"), {"head": PREVIOUS_HEAD})


async def snapshot(conn, schema):
    queries = {
        "columns": """SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
            a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
            LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
            WHERE n.nspname=:schema AND c.relkind='r' AND c.relname<>'alembic_version'
            ORDER BY c.relname,a.attname""",
        "indexes": """SELECT tablename,indexname,indexdef FROM pg_indexes
            WHERE schemaname=:schema AND tablename<>'alembic_version'
            ORDER BY tablename,indexname""",
        "constraints": """SELECT t.relname,c.conname,c.contype,pg_get_constraintdef(c.oid)
            FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid
            JOIN pg_namespace n ON n.oid=t.relnamespace
            WHERE n.nspname=:schema AND t.relname<>'alembic_version'
            ORDER BY t.relname,c.conname""",
        "rls": """SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=:schema AND c.relkind='r' AND c.relname<>'alembic_version'
            ORDER BY c.relname""",
        "policies": """SELECT tablename,policyname,permissive,roles,cmd,qual,with_check
            FROM pg_policies WHERE schemaname=:schema ORDER BY tablename,policyname""",
    }
    result = {}
    for name, query in queries.items():
        rows = (await conn.execute(text(query), {"schema": schema})).all()
        result[name] = [
            tuple(
                value.replace(f"{schema}.", "") if isinstance(value, str) else value
                for value in row
            )
            for row in rows
        ]
    return result


@pytest.mark.parametrize("previous_head", [PREVIOUS_HEAD, "e7a8192b4c5d"])
async def test_fresh_upgrade_and_bootstrap_repair_have_identical_schema(engine, previous_head):
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            snapshots = []
            for mode in ("fresh", "upgrade", "bootstrap"):
                schema = await create_schema(conn, mode)
                if mode == "upgrade":
                    await conn.run_sync(migrate, previous_head)
                elif mode == "bootstrap":
                    await bootstrap_snapshot(conn)
                await conn.run_sync(migrate)
                assert await conn.run_sync(database_schema_state, _local_alembic_heads()) == "current"
                snapshots.append(await snapshot(conn, schema))
            assert snapshots[0] == snapshots[1] == snapshots[2]
        finally:
            await transaction.rollback()


@pytest.mark.parametrize("bootstrap", [False, True])
async def test_rls_is_enforced_for_non_owner_role(engine, bootstrap):
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            schema = await create_schema(conn, "rls")
            if bootstrap:
                await bootstrap_snapshot(conn)
            else:
                await conn.run_sync(migrate)
            users = [uuid4(), uuid4()]
            for user_id in users:
                browser_id, run_id, tenant_id = uuid4(), uuid4(), uuid4()
                expires_at = datetime.now(UTC)
                rows = {
                    "cloud_browser_sessions": {
                        "id": browser_id, "user_id": user_id, "tenant_id": tenant_id,
                        "agent_id": uuid4(), "chat_session_id": uuid4(), "request_id": uuid4(),
                        "request_digest": "test", "origins": ["*"], "status": "closed",
                        "control": "agent", "control_epoch": 1, "expires_at": expires_at,
                    },
                    "cloud_browser_run_grants": {
                        "run_id": run_id, "session_id": browser_id, "user_id": user_id,
                        "tenant_id": tenant_id, "expires_at": expires_at,
                    },
                    "cloud_browser_commands": {
                        "session_id": browser_id, "request_id": "test", "user_id": user_id,
                        "run_id": run_id, "epoch": 1, "operation": "observe", "digest": "test",
                        "state": "succeeded",
                    },
                    "cloud_browser_handoffs": {
                        "session_id": browser_id, "user_id": user_id, "source_run_id": run_id,
                        "epoch": 2, "reason": "test", "expires_at": expires_at,
                    },
                    "cloud_browser_profiles": {"user_id": user_id, "tenant_id": tenant_id, "name": "Test"},
                    "chat_runs": {
                        "session_id": uuid4(),
                        "user_id": user_id,
                        "assistant_message_id": uuid4(),
                        "owner": "test",
                        "request": {},
                    },
                    "chat_run_events": {
                        "run_id": uuid4(),
                        "sequence": 1,
                        "user_id": user_id,
                        "payload": {},
                    },
                    "memory_changes": {
                        "user_id": user_id,
                        "kind": "test",
                        "before": {},
                        "after": {},
                    },
                    "memory_versions": {
                        "memory_id": uuid4(),
                        "version": 1,
                        "user_id": user_id,
                        "kind": "test",
                        "snapshot": {},
                    },
                    "memory_organize_plans": {
                        "user_id": user_id,
                        "layer": "L1",
                        "groups": [],
                        "originals": {},
                    },
                }
                for table, row in rows.items():
                    await conn.execute(Base.metadata.tables[table].insert().values(**row))
            if bootstrap:
                # Existing data survives the repair; only the missing policies change.
                await conn.run_sync(migrate)
            # A migration executes with SET LOCAL row_security=off. Emulate the next
            # application transaction, while retaining this disposable schema.
            await conn.execute(text('SET LOCAL row_security = on'))
            role = f"schema_reader_{uuid4().hex}"
            await conn.execute(text(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
            await conn.execute(text(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"'))
            await conn.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA "{schema}" TO "{role}"'))
            await conn.execute(text(f'SET LOCAL ROLE "{role}"'))
            for user_id in users:
                await conn.execute(
                    text("SELECT set_config('app.current_user_id', :uid, true)"),
                    {"uid": str(user_id)},
                )
                for table in RLS_TABLES:
                    visible = (
                        (await conn.execute(text(f'SELECT user_id FROM "{table}"'))).scalars().all()
                    )
                    assert visible == [user_id]
            await conn.execute(text("SELECT set_config('app.current_user_id', '', true)"))
            for table in RLS_TABLES:
                assert await conn.scalar(text(f'SELECT count(*) FROM "{table}"')) == 0
        finally:
            await transaction.rollback()


async def test_unversioned_partial_database_is_rejected(engine):
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            await create_schema(conn, "unknown")
            await conn.execute(text("CREATE TABLE cron_jobs (id INTEGER)"))
            assert await conn.run_sync(database_schema_state, _local_alembic_heads()) == "legacy"
            with pytest.raises(RuntimeError, match="未标记版本"):
                await conn.run_sync(migrate)
            assert await conn.scalar(text("SELECT to_regclass('users')")) is None
        finally:
            await transaction.rollback()


async def test_explicit_alembic_rejects_unknown_historical_ownership(engine):
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            await create_schema(conn, "ownership")
            await bootstrap_snapshot(conn)
            # Legacy nullable ownership must fail before any migration changes the schema.
            await conn.execute(text("ALTER TABLE cron_jobs ALTER COLUMN tenant_id DROP NOT NULL"))
            await conn.execute(
                text("""INSERT INTO cron_jobs
                    (id, schedule_version, user_id, tenant_id, name, cron_expr, message, is_active, task_config, created_at)
                    VALUES (:id, :version, :uid, NULL, 'historical', '0 0 * * *', 'do nothing', false, '{}', now())"""),
                {"id": uuid4(), "version": uuid4(), "uid": uuid4()},
            )
            with pytest.raises(RuntimeError, match="无法确定租户"):
                await conn.run_sync(migrate)
            assert (
                await conn.scalar(text("SELECT version_num FROM alembic_version")) == PREVIOUS_HEAD
            )
            assert await conn.scalar(text("SELECT tenant_id FROM cron_jobs")) is None
        finally:
            await transaction.rollback()


async def test_schema_repair_does_not_fabricate_historical_timestamps(engine):
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            await create_schema(conn, "timestamps")
            await conn.run_sync(migrate, PREVIOUS_HEAD)
            await conn.execute(
                text("""INSERT INTO memory_changes
                (id,user_id,kind,before,after,created_at)
                VALUES (:id,:uid,'test','{}','{}',NULL)"""),
                {"id": uuid4(), "uid": uuid4()},
            )
            # PostgreSQL rolls the failed repair back to the savepoint, keeping
            # both the historical NULL and its old revision unchanged.
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await conn.run_sync(migrate)
            assert (
                await conn.scalar(text("SELECT version_num FROM alembic_version")) == PREVIOUS_HEAD
            )
            assert await conn.scalar(text("SELECT created_at FROM memory_changes")) is None
        finally:
            await transaction.rollback()


async def test_permission_release_preserves_legacy_scope_without_granting_admin_or_picking_recipient(engine):
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            await create_schema(conn, "permission_rollout")
            await conn.run_sync(migrate, "80ea28332137")
            ids = {k: uuid4() for k in ("uid", "ui", "tid", "aid", "cid")}
            # The selected tenant differs from the execution tenant. Neither implies a role.
            for statement in (
                """INSERT INTO tenants (id,name,slug) VALUES (:ui,'Selected','selected'),(:tid,'Source','source')""",
                """INSERT INTO users (id,username,email,password_hash,tenant_id,role,is_active,created_at,updated_at)
                   VALUES (:uid,'legacy','legacy@example.org','unused',:ui,'admin',true,now(),now())""",
                """INSERT INTO tenant_memberships (user_id,tenant_id) VALUES (:uid,:ui),(:uid,:tid)""",
                """INSERT INTO agents (id,tenant_id,name,icon,enabled_tools,enable_memory_extraction,enable_retry,
                   is_active,created_by,created_at,updated_at)
                   VALUES (:aid,:tid,'Agent','chat','[]',false,true,true,:uid,now(),now())""",
                """INSERT INTO channel_configs (id,tenant_id,channel_type,name,agent_id,app_id,app_secret_encrypted,
                   mode,status,channel_key,tool_blacklist,created_by)
                   VALUES (:cid,:tid,'feishu','Bot',:aid,'app','unused','webhook','enabled','bot','[]',:uid)""",
                """INSERT INTO channel_bindings (id,external_id,user_id,tenant_id,channel_id)
                   SELECT gen_random_uuid(),'sample'||i,:uid,:tid,:cid FROM generate_series(1,2) i""",
                """INSERT INTO cron_jobs (id,user_id,name,task_config,is_active,tenant_id,created_at,agent_id,
                   channel_id,cron_expr) VALUES (gen_random_uuid(),:uid,'Job','{}',true,:tid,now(),:aid,:cid,'0 8 * * *')""",
                """INSERT INTO mcp_servers (id,name,transport_type,url,headers,is_active,timeout,status,
                   created_at,updated_at,tenant_id)
                   VALUES (gen_random_uuid(),'MCP','sse','https://example.invalid','{}',false,25,
                           'disconnected',now(),now(),:tid)""",
                """INSERT INTO remote_tools (id,name,label,description,method,url_template,parameters_schema,auth_type,
                   timeout,is_active,created_at,updated_at,tenant_id)
                   VALUES (gen_random_uuid(),'api','sample','none','GET','https://example.invalid','{}',
                           'none',25,false,now(),now(),:tid)""",
                """INSERT INTO skills (id,user_id,name,tags,category,use_count,success_count,is_active,version,
                   is_public,execution_log,created_at,updated_at)
                   VALUES (gen_random_uuid(),:uid,'Skill','[]','test',0,0,true,1,false,'[]',now(),now())""",
                """INSERT INTO workspaces (id,user_id,name,slug,file_count,total_size_bytes,is_default,created_at,updated_at)
                   VALUES (gen_random_uuid(),:uid,'Old','old',0,0,true,now(),now())""",
                """INSERT INTO sessions (id,user_id,is_pinned,is_archived,created_at,updated_at)
                   VALUES (gen_random_uuid(),:uid,false,false,now(),now())""",
            ):
                await conn.execute(text(statement), ids)
            await conn.run_sync(migrate)
            assert (await conn.execute(text("SELECT role,tenant_id FROM users"))).one() == ("admin", ids["ui"])
            assert (await conn.scalars(text("SELECT role FROM tenant_memberships"))).all() == ["member", "member"]
            assert (await conn.execute(text(
                "SELECT tenant_owned,visibility,created_by,tenant_id FROM channel_configs"
            ))).one() == (True, "legacy", ids["uid"], ids["tid"])
            assert await conn.scalar(text("SELECT count(*) FROM channel_bindings")) == 2
            assert (await conn.execute(text(
                "SELECT tenant_id,channel_id,channel_binding_id FROM cron_jobs"
            ))).one() == (ids["tid"], ids["cid"], None)
            for table in ("mcp_servers", "remote_tools"):
                assert (await conn.execute(text(
                    f"SELECT tenant_owned,visibility,created_by,tenant_id FROM {table}"
                ))).one() == (True, "tenant", None, ids["tid"])
            for table in ("skills", "workspaces", "sessions"):
                assert (await conn.execute(text(f"SELECT user_id,tenant_id FROM {table}"))).one() == (ids["uid"], None)
        finally:
            await transaction.rollback()
