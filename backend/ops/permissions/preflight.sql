\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
-- Fail rather than report partial inventories under a row-filtered database role.
SET LOCAL row_security = off;
DO $$
BEGIN
  IF current_setting('server_version_num')::int < 150000 THEN
    RAISE EXCEPTION 'PostgreSQL 15 or later is required';
  END IF;
  IF (SELECT count(*) FROM alembic_version) <> 1 OR
     NOT EXISTS (SELECT 1 FROM alembic_version WHERE version_num = '80ea28332137') THEN
    RAISE EXCEPTION 'Expected the reviewed baseline 80ea28332137';
  END IF;
END $$;

\ir inventory.sql

-- All existing memberships will start as members. Every enabled tenant needs an explicit admin.
SELECT id AS needs_explicit_admin, name FROM tenants WHERE is_active ORDER BY name, id;

SELECT j.tenant_id, j.id AS job_id, j.user_id, j.channel_id,
       c.status, count(b.id) AS matching_bindings, count(b.id) <> 1 AS needs_recipient_review
FROM cron_jobs j
LEFT JOIN channel_configs c ON c.id = j.channel_id AND c.tenant_id = j.tenant_id
LEFT JOIN channel_bindings b ON b.channel_id = c.id AND b.tenant_id = j.tenant_id AND b.user_id = j.user_id
WHERE j.channel_id IS NOT NULL
GROUP BY j.id, c.status ORDER BY j.tenant_id, j.id;

SELECT (SELECT count(*) FROM skills) AS skills_without_tenant,
       (SELECT count(*) FROM workspaces) AS workspaces_without_tenant,
       (SELECT count(*) FROM sessions s LEFT JOIN agents a ON a.id = s.agent_id WHERE a.id IS NULL)
         AS sessions_without_agent_tenant,
       (SELECT count(*) FROM token_usage_daily) AS historic_account_usage_rows,
       (SELECT count(*) FROM users WHERE is_active AND role = 'superadmin') AS active_platform_admins;
ROLLBACK;
