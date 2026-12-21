-- Shared by preflight.sql and verify.sql in a read-only transaction.
-- Include identifiers needed to approve grants, never content, credentials or external identities.
SELECT current_setting('server_version') AS postgres, version_num AS alembic_revision
FROM alembic_version;

SELECT role AS legacy_platform_role, is_active, count(*) AS accounts
FROM users GROUP BY role, is_active ORDER BY role, is_active;

SELECT u.id AS user_id, u.username, u.role AS recorded_role, u.is_active,
       m.tenant_id, t.name AS tenant_name, t.is_active AS tenant_active
FROM users u
LEFT JOIN tenant_memberships m ON m.user_id = u.id
LEFT JOIN tenants t ON t.id = m.tenant_id
WHERE u.role IN ('admin', 'superadmin')
ORDER BY u.username, m.tenant_id;

SELECT t.id AS tenant_id, t.name, t.is_active,
       count(u.id) FILTER (WHERE u.is_active) AS active_members,
       count(u.id) FILTER (WHERE u.is_active AND u.role IN ('admin', 'superadmin')) AS legacy_managers
FROM tenants t LEFT JOIN tenant_memberships m ON m.tenant_id = t.id
LEFT JOIN users u ON u.id = m.user_id
GROUP BY t.id ORDER BY t.name, t.id;

WITH resources(kind, id, tenant_id, owner_id) AS (
    SELECT 'agent', id, tenant_id, created_by FROM agents
    UNION ALL SELECT 'knowledge', id, tenant_id, created_by FROM knowledge_bases
    UNION ALL SELECT 'graph', id, tenant_id, created_by FROM graph_knowledge_bases
    UNION ALL SELECT 'channel', id, tenant_id, created_by FROM channel_configs
    UNION ALL SELECT 'job', id, tenant_id, user_id FROM cron_jobs
)
SELECT r.kind, r.id, r.tenant_id, r.owner_id
FROM resources r
LEFT JOIN tenants t ON t.id = r.tenant_id
LEFT JOIN users u ON u.id = r.owner_id
LEFT JOIN tenant_memberships m ON m.user_id = r.owner_id AND m.tenant_id = r.tenant_id
WHERE t.id IS NULL OR u.id IS NULL OR NOT u.is_active OR m.user_id IS NULL
ORDER BY r.kind, r.tenant_id, r.id;

SELECT c.tenant_id, c.id AS channel_id, c.created_by, c.channel_type, c.status, c.agent_id,
       a.id IS NOT NULL AS same_tenant_agent,
       (SELECT count(*) FROM channel_bindings b WHERE b.channel_id = c.id) AS bindings,
       (SELECT count(*) FROM cron_jobs j WHERE j.channel_id = c.id) AS linked_jobs
FROM channel_configs c LEFT JOIN agents a ON a.id = c.agent_id AND a.tenant_id = c.tenant_id
ORDER BY c.tenant_id, c.id;

SELECT b.tenant_id, b.channel_id, b.user_id, count(*) AS identity_count,
       c.id IS NOT NULL AS same_tenant_channel, m.user_id IS NOT NULL AS member
FROM channel_bindings b
LEFT JOIN channel_configs c ON c.id = b.channel_id AND c.tenant_id = b.tenant_id
LEFT JOIN tenant_memberships m ON m.user_id = b.user_id AND m.tenant_id = b.tenant_id
GROUP BY b.tenant_id, b.channel_id, b.user_id, c.id, m.user_id
ORDER BY b.tenant_id, b.channel_id, b.user_id;

SELECT t.id AS tenant_id,
       (SELECT count(*) FROM mcp_servers s WHERE s.tenant_id = t.id) AS mcp_servers,
       (SELECT count(*) FROM remote_tools r WHERE r.tenant_id = t.id) AS remote_tools
FROM tenants t ORDER BY t.id;


SELECT id AS remote_tool_without_tenant FROM remote_tools WHERE tenant_id IS NULL ORDER BY id;
