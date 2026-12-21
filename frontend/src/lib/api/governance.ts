import { request, queryString } from './transport';

export interface TenantLimits {
  monthly_token_limit: number | null;
  active_job_limit: number | null;
  agent_api_enabled: boolean;
  title_model_id: string | null;
}

export interface TenantUsage extends TenantLimits {
  monthly_tokens: number;
  active_jobs: number;
}

export const resourceNames = {
  agent: '智能体', channel: '通知与对话渠道', cron: '定时任务', knowledge: '知识库', graph: '知识图谱',
  mcp: 'MCP 服务', remote: '远程工具', skill: '技能共享', pet: '租户宠物',
};

export type ResourceKind = keyof typeof resourceNames;

export interface GovernedResource {
  id: string;
  kind: ResourceKind;
  owner_id: string | null;
  owner: string | null;
  name: string | null;
  tenant_owned: boolean;
  shared: boolean;
  active: boolean;
  suspended: boolean;
  created_at: string;
}

export interface PlatformUsage {
  id: string;
  name: string;
  is_active: boolean;
  admins: number;
  tokens: number;
  requests: number;
}

export interface AuditItem {
  id: number;
  user_id: string | null;
  tenant_id: string | null;
  action: string;
  resource: string | null;
  created_at: string;
  details: Record<string, unknown> | null;
}

type Page<T> = { items: T[]; total: number };

export const governanceApi = {
  usage: () => request<TenantUsage>('/governance/limits'),
  setLimits: (limits: Partial<TenantLimits>) => request<TenantUsage>('/governance/limits', {
    method: 'PATCH', body: JSON.stringify(limits),
  }),
  resources: (page: number, kind?: ResourceKind, ownerId?: string) =>
    request<Page<GovernedResource>>('/governance/resources' + queryString({ page, kind, owner_id: ownerId })),
  suspend: (item: GovernedResource, reason: string) => request<void>(
    '/governance/resources/' + item.kind + '/' + item.id + '/suspension',
    { method: 'PUT', body: JSON.stringify({ suspended: !item.suspended, reason }) },
  ),
  audit: (platform: boolean, page: number, action?: string) =>
    request<Page<AuditItem>>('/admin/audit-logs' + (platform ? '' : '/tenant') + queryString({ page, page_size: 20, action })),
  platform: () => request<PlatformUsage[]>('/governance/platform'),
};
