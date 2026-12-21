\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL row_security = off;
DO $$
BEGIN
  IF (SELECT count(*) FROM alembic_version) <> 1 OR
     NOT EXISTS (SELECT 1 FROM alembic_version WHERE version_num = 'be93fe09d11a') THEN
    RAISE EXCEPTION 'Expected permissions release be93fe09d11a';
  END IF;
END $$;
\ir inventory.sql

-- Compare old grants against explicit roles. A difference is not a grant request.
SELECT m.tenant_id, m.user_id, u.username, u.is_active,
       u.role IN ('superadmin','admin') AS legacy_manager, m.role AS tenant_role
FROM tenant_memberships m JOIN users u ON u.id = m.user_id
WHERE u.role IN ('superadmin','admin') OR m.role = 'admin'
ORDER BY m.tenant_id, u.username;

SELECT t.id AS needs_admin, t.name
FROM tenants t WHERE t.is_active AND NOT EXISTS (
    SELECT 1 FROM tenant_memberships m JOIN users u ON u.id = m.user_id
    WHERE m.tenant_id = t.id AND m.role = 'admin' AND u.is_active
) ORDER BY t.name, t.id;

SELECT j.tenant_id, j.id AS job_id, j.user_id, j.channel_id, j.channel_binding_id, c.status,
       count(b.id) AS matching_bindings
FROM cron_jobs j
LEFT JOIN channel_configs c ON c.id = j.channel_id AND c.tenant_id = j.tenant_id
LEFT JOIN channel_bindings b ON b.channel_id = c.id AND b.tenant_id = j.tenant_id AND b.user_id = j.user_id
  AND (j.channel_binding_id IS NULL OR j.channel_binding_id = b.id)
WHERE j.channel_id IS NOT NULL
GROUP BY j.id, c.status
HAVING count(b.id) <> 1 OR c.status IS DISTINCT FROM 'enabled'
ORDER BY j.tenant_id, j.id;

SELECT (SELECT count(*) FROM skills WHERE tenant_id IS NULL) AS archived_skills,
       (SELECT count(*) FROM workspaces WHERE tenant_id IS NULL) AS archived_workspaces,
       (SELECT count(*) FROM sessions s LEFT JOIN agents a ON a.id = s.agent_id
        WHERE s.tenant_id IS NULL AND a.id IS NULL) AS sessions_without_agent_tenant,
       (SELECT count(*) FROM channel_configs WHERE visibility = 'legacy') AS legacy_channels,
       (SELECT count(*) FROM users WHERE is_active AND role = 'superadmin') AS active_platform_admins;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM users WHERE is_active AND role = 'superadmin') THEN
    RAISE EXCEPTION 'No active platform administrator';
  END IF;
  IF EXISTS (SELECT 1 FROM tenants t WHERE t.is_active AND NOT EXISTS (
      SELECT 1 FROM tenant_memberships m JOIN users u ON u.id = m.user_id
      WHERE m.tenant_id = t.id AND m.role = 'admin' AND u.is_active
  )) THEN
    RAISE EXCEPTION 'Enabled tenant without an active administrator';
  END IF;
END $$;
ROLLBACK;
