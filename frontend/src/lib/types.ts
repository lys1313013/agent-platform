/** Shared types matching the backend API schema */

export interface TokenPair {
  access_token: string;
  refresh_token: string;
  token_type: string;
}

export interface ChatAttachment {
  key: string;
  url: string;
  mime: string;
  size: number;
  filename: string;
}

export interface FileAttachmentRef {
  file_id: string;
  filename: string;
  mime: string;
  size: number;
  workspace_path: string;
}

export interface Session {
  browser_private?: boolean;
  id: string;
  title: string | null;
  agent_id: string | null;
  workspace_id: string | null;
  is_pinned: boolean;
  is_archived: boolean;
  source: string;
  created_at: string;
  updated_at: string;
}

export interface Message {
  id: string;
  role: 'user' | 'assistant' | 'system' | 'tool';
  content: string | null;
  tool_calls?: Record<string, unknown>[] | null;
  tool_call_id?: string | null;
  token_usage?: Record<string, unknown> | null;
  attachments?: ChatAttachment[] | null;
  file_attachments?: FileAttachmentRef[] | null;
  file_changes?: FileChangeInfo[] | null;
  reasoning?: Array<{ id: string; content: string; tool_call_index?: number }> | null;
  created_at: string;
}

/** Client-side state for a user message awaiting acceptance. */
export type ChatDisplayMessage = Message & { sending?: boolean };

export interface FileChangeInfo {
  action: 'created' | 'modified' | 'deleted';
  workspace_id: string;
  path: string;
  filename: string;
  mime_type: string;
  size: number;
}

export interface SessionDetail extends Session {
  messages: Message[];
  has_more_messages: boolean;
}

export interface PageActionInfo {
  name: string;
  description: string;
  risk: 'read' | 'write' | 'dangerous';
}

/** 页面上报上下文（docs/22-浏览器页面自动化） */
export interface PageContext {
  page_path: string;
  page_title: string;
  actions: PageActionInfo[];
  snapshot_version?: number;
  dangerous_refs?: string[];
}

export interface ChatRequest {
  browser_grant_id?: string;
  cloud_browser_session_id?: string;
  session_id?: string | null;
  agent_id?: string | null;
  message: string;
  attachments?: ChatAttachment[] | null;
  file_attachments?: FileAttachmentRef[] | null;
  page_context?: PageContext | null;
}

export interface ChatResponse {
  session_id: string;
  message_id: string;
  content: string;
  tool_calls_count: number;
  done: boolean;
  reasoning?: Array<{ id: string; content: string; tool_call_index?: number }>;
}

export interface CommandArgMeta {
  name: string;
  required: boolean;
  variadic: boolean;
  choices: string[] | null;
  hint: string | null;
}

export interface CommandMeta {
  name: string;
  aliases: string[];
  group: string;
  desc: string;
  usage: string;
  args: CommandArgMeta[];
  dynamic: boolean;
}

export interface ModelMeta {
  id: string;
  name: string;
  provider: string | null;
  is_default: boolean;
}

/** Streaming state during a WebSocket conversation */
export interface StreamingState {
  thinking: string;
  toolCalls: ToolCallInfo[];
  finalText: string;
  isStreaming: boolean;
  // Delegation tracking
  delegations: DelegationInfo[];
  // Action order: tracks interleaved order of thinking, tool calls, delegations, and confirmations
  actionOrder: Array<{ type: 'thinking' | 'tool' | 'delegation' | 'confirmation'; id: string }>;
  // Thinking chunks — individual reasoning blocks keyed by id for inline rendering
  thinkingChunks: Array<{ id: string; content: string }>;
  // Confirmation tracking
  confirmations: ConfirmationRequest[];
  confirmationsResolved: Record<string, ConfirmationResolvedInfo>;
  fileChanges: FileChangeInfo[];
}

export interface ToolCallInfo {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
  result?: ToolResultInfo;
  confirmation?: PersistedConfirmation;
}

export interface PersistedConfirmation {
  confirmation_id: string;
  question: string;
  mode: ConfirmationMode;
  options?: ConfirmationOption[];
  table_schema?: TableSchema;
  context: ConfirmationContext;
  resolved?: ConfirmationResolvedInfo;
}

export interface ToolResultInfo {
  status: string;
  preview: string;
}

export interface WsServerMessage {
  type:
    | 'thinking'
    | 'tool_call'
    | 'tool_result'
    | 'text'
    | 'text_delta'
    | 'done'
    | 'error'
    | 'session'
    | 'session_title'
    | 'command_result'
    | 'delegation_start'
    | 'delegation_end'
    | 'confirmation_required'
    | 'confirmation_resolved'
    | 'file_changes';
  content?: string;
  id?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  tool_call_id?: string;
  status?: string;
  preview?: string;
  message?: string;
  // Command result fields
  data?: Record<string, unknown>;
  // Delegation fields
  delegation_id?: string;
  child_agent_id?: string;
  child_agent_name?: string;
  child_agent_icon?: string;
  task?: string;
  error?: string;
  duration_ms?: number;
  result_preview?: string;
  // Session field
  session_id?: string;
  // Auto-generated session title
  title?: string;
  // Confirmation fields
  confirmation_id?: string;
  question?: string;
  mode?: string;
  options?: import('./types').ConfirmationOption[];
  table_schema?: import('./types').TableSchema;
  context?: import('./types').ConfirmationContext;
  selected_options?: string[];
  user_input?: string;
  table_data?: Record<string, unknown>[];
  resolved_at?: string;
  created_at?: string;
  file_changes?: FileChangeInfo[];
}

// ---- Memory ----

export type MemoryLayer = 'L1' | 'L2' | 'L3';

export interface Memory {
  version: number;
  agent_id: string | null;
  id: string;
  layer: MemoryLayer;
  content: string;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface MemoryListResponse {
  items: Memory[];
  total: number;
  layer: MemoryLayer | null;
}

export interface MemorySearchResult extends Memory {
  score: number;
}

export interface MemorySnapshot extends Memory {
  exists: boolean;
}
export interface MemoryOrganizePreview {
  id: string;
  groups: Array<{ id: string; ids: string[]; target_id: string; content: string; reason: string }>;
  originals: Record<string, MemorySnapshot>;
  scanned: number;
  total: number;
  warnings: string[];
  next_offset: number | null;
}
export interface MemoryChange {
  id: string;
  kind: string;
  before: Record<string, MemorySnapshot>;
  after: Record<string, MemorySnapshot>;
  undone_by: string | null;
  created_at: string;
}
export interface MemoryHistory {
  current_version: number | null;
  versions: Array<{ version: number; kind: string; change_id: string | null; snapshot: MemorySnapshot; created_at: string }>;
  sources: Array<{ id: string; title: string | null }>;
  legacy_revisions: Array<{ content: string; updated_at?: string; action?: string }>;
  has_more: boolean;
}

export type DailyHighlightType = 'decision' | 'todo' | 'fact' | 'event';

export interface DailyHighlight {
  type: DailyHighlightType;
  text: string;
}

export interface DailyMemory {
  agent_id: string | null;
  id: string;
  date: string; // YYYY-MM-DD
  content: string;
  highlights: DailyHighlight[];
  source_session_ids: string[];
  created_at: string;
  updated_at: string;
}

// ---- Skills ----

export interface SkillFile {
  path: string;
  type: 'script' | 'reference' | 'asset';
  description: string;
  language: string;
  size: number;
}

export interface SkillSource {
  type?: string;
  agent_id?: string | null;
  session_id?: string;
  at?: string;
  summary?: string;
  files_added?: string[];
  files_removed?: string[];
  files_modified?: string[];
}

export interface Skill {
  can_edit?: boolean;
  provenance?: { created?: SkillSource; modified?: SkillSource };
  verification?: { status?: string; note?: string };
  id: string;
  name: string;
  description: string | null;
  content: string | null;
  tags: string[];
  category: string;
  trigger_condition: string | null;
  use_count: number;
  success_count: number;
  is_public: boolean;
  is_active: boolean;
  version: number;
  files: SkillFile[];
  last_used_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface SkillVersion {
  snapshot?: Partial<Skill>;
  id: string;
  skill_id: string;
  version: number;
  content: string;
  created_at: string;
}

export interface SkillListResponse {
  items: Skill[];
  total: number;
  category: string | null;
}

export interface SkillSearchResult {
  can_edit?: boolean;
  provenance?: Skill['provenance'];
  verification?: Skill['verification'];
  is_public?: boolean;
  id: string;
  name: string;
  description: string | null;
  category: string;
  tags: string[];
  use_count: number;
  success_count: number;
  version: number;
  files: SkillFile[];
  score: number;
}

/** GitHub repo metadata attached to skills.sh entries (None when unavailable). */
export interface SkillsShRepoMeta {
  stars: number | null;
  forks: number | null;
  repo_description: string | null;
  language: string | null;
  license: string | null;
}

export interface SkillsShSearchItem extends SkillsShRepoMeta {
  skill_id: string;
  name: string;
  source: string;
  installs: number;
  url: string;
}

export interface SkillsShResolveResult extends SkillsShRepoMeta {
  source: string;
  skill_id: string;
  name: string;
  description: string | null;
  category: string;
  tags: string[];
  installs: number;
  content_preview: string;
  files: Array<{ filename: string; type: string; size: number }>;
}

export interface SkillsShImportResult {
  imported: Skill[];
  errors: Array<{ source: string; skill_id: string; error: string }>;
}

// ---- Tools ----

export interface ToolInfo {
  name: string;
  description: string;
  label: string;
  category: string;
  permission_level: string;
  requires_sandbox: boolean;
  timeout: number;
  method?: string;
  parameters?: Record<string, unknown>;
}

// ---- Remote Tools ----

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH';
export type AuthType = 'none' | 'bearer' | 'api_key' | 'basic' | 'custom_header';

export interface RemoteTool {
  configured_name?: string;
  visibility: 'private' | 'tenant';
  tenant_owned: boolean;
  can_edit: boolean;
  id: string;
  name: string;
  label: string;
  description: string;
  method: HttpMethod;
  url_template: string;
  parameters_schema: Record<string, unknown>;
  headers: Record<string, string> | null;
  auth_type: AuthType;
  auth_config_masked: Record<string, unknown> | null;
  query_params: Record<string, string> | null;
  body_template: Record<string, unknown> | null;
  response_extract: string | null;
  timeout: number;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface RemoteToolCreate {
  visibility?: 'private' | 'tenant';
  tenant_owned?: boolean;
  name: string;
  label: string;
  description: string;
  method: HttpMethod;
  url_template: string;
  parameters_schema: Record<string, unknown>;
  headers?: Record<string, string> | null;
  auth_type?: AuthType;
  auth_config?: Record<string, unknown> | null;
  query_params?: Record<string, string> | null;
  body_template?: Record<string, unknown> | null;
  response_extract?: string | null;
  timeout?: number;
  is_active?: boolean;
}

export interface RemoteToolUpdate {
  visibility?: 'private' | 'tenant';
  name?: string;
  label?: string;
  description?: string;
  method?: HttpMethod;
  url_template?: string;
  parameters_schema?: Record<string, unknown>;
  headers?: Record<string, string> | null;
  auth_type?: AuthType;
  auth_config?: Record<string, unknown> | null;
  query_params?: Record<string, string> | null;
  body_template?: Record<string, unknown> | null;
  response_extract?: string | null;
  timeout?: number;
  is_active?: boolean;
}

export interface RemoteToolTestResult {
  success: boolean;
  status_code: number | null;
  response_body: string | null;
  duration_ms: number;
  error: string | null;
}

// ---- Channels ----

export type ChannelType = 'feishu' | 'dingtalk' | 'wecom' | 'wecom_bot';
export type ChannelMode = 'websocket' | 'webhook';
export type ChannelStatus = 'enabled' | 'disabled' | 'error';

export interface ChannelOption {
  id: string;
  channel_type: ChannelType;
  name: string;
  status: ChannelStatus;
  tenant_owned: boolean;
  is_mine: boolean;
  matches_agent: boolean;
}

export interface Channel {
  visibility: 'private' | 'tenant' | 'legacy';
  tenant_owned: boolean;
  bindings_count: number;
  jobs_count: number;
  id: string;
  channel_type: ChannelType;
  name: string;
  agent_id: string;
  app_id: string;
  mode: ChannelMode;
  status: ChannelStatus;
  channel_key: string;
  tool_blacklist: string[];
  enable_streaming: boolean;
  extra_config: Record<string, unknown>;
  last_error: string | null;
  created_at: string;
  updated_at: string;
  webhook_url?: string;
}

export interface ChannelCreate {
  visibility?: 'tenant' | 'private';
  tenant_owned?: boolean;
  name: string;
  channel_type?: ChannelType;
  agent_id: string;
  app_id: string;
  app_secret: string;
  encrypt_key?: string | null;
  verification_token?: string | null;
  mode: ChannelMode;
  tool_blacklist?: string[];
  enable_streaming?: boolean;
  extra_config?: Record<string, unknown>;
}

export interface ChannelUpdate {
  visibility?: 'tenant' | 'private';
  name?: string;
  agent_id?: string;
  app_id?: string;
  app_secret?: string;
  encrypt_key?: string | null;
  verification_token?: string | null;
  mode?: ChannelMode;
  tool_blacklist?: string[];
  enable_streaming?: boolean;
  extra_config?: Record<string, unknown>;
}

export interface ChannelBinding {
  channel_id: string | null;
  id: string;
  tenant_id: string;
  external_id: string;
  user_id: string;
  created_at: string;
  updated_at: string;
}

// ---- Agents ----

export interface Agent {
  tenant_owned?: boolean;
  cloud_browser_enabled?: boolean;
  id: string;
  name: string;
  description: string | null;
  icon: string;
  system_prompt?: string | null;
  model_id: string | null;
  model_name: string | null;
  enabled_tools: string[];
  mcp_server_ids: string[];
  mcp_all_tools_server_ids: string[];
  temperature?: number | null;
  max_iterations?: number | null;
  welcome_message?: string | null;
  starter_prompts?: Array<{ label: string; icon: string }> | null;
  enable_memory_extraction?: boolean;
  enable_retry?: boolean;
  enable_auto_title?: boolean;
  is_active: boolean;
  skill_ids: string[];
  knowledge_base_ids: string[];
  graph_knowledge_base_ids: string[];
  // Multi-agent relationships
  parent_ids: string[];
  child_ids: string[];
  children_count: number;
  tenant_id: string;
  created_by: string;
  visibility: 'tenant' | 'private';
  can_edit: boolean;
}

/** 用户端门户的 agent 精简信息（GET /api/portal/agents，已脱敏） */
export interface PortalAgent {
  cloud_browser_enabled?: boolean;
  local_browser_enabled?: boolean;
  id: string;
  name: string;
  description: string | null;
  icon: string;
  welcome_message: string | null;
  starter_prompts: Array<{ label: string; icon: string }> | null;
}

export interface AgentStats {
  total_sessions: number;
  total_messages: number;
  last_active_at: string | null;
}

// ---- Delegation (Multi-Agent) ----

export type DelegationStatus = 'running' | 'completed' | 'failed' | 'timeout';

export interface DelegationInfo {
  delegation_id: string;
  child_agent_id: string;
  child_agent_name: string;
  child_agent_icon?: string;
  task: string;
  status: DelegationStatus;
  thinking?: string;
  toolCalls?: ToolCallInfo[];
  result?: string;
  error?: string;
  duration_ms?: number;
  /** Whether this is a dynamically spawned temporary sub-agent (no persistent agent). */
  is_dynamic?: boolean;
  /** The parent's delegate_task tool_call_id — used for correct actionOrder positioning */
  tool_call_id?: string;
}

// ---- User Confirmation (AskUserQuestion) ----

export type ConfirmationMode = 'single_select' | 'multi_select' | 'free_input' | 'approve' | 'table_input';
export type RiskLevel = 'low' | 'medium' | 'high' | 'critical';
export type ConfirmationCategory = 'plan' | 'tool_confirm' | 'clarify' | 'skill_save' | 'batch_action';
export type ConfirmationStatus = 'pending' | 'approved' | 'rejected' | 'modified' | 'timeout';

export interface ConfirmationOption {
  id: string;
  label: string;
  description?: string;
  preview?: string;
}

export type TableColumnType = 'text' | 'number' | 'date' | 'select' | 'boolean';

export interface TableColumnDef {
  key: string;
  title: string;
  type?: TableColumnType;
  required?: boolean;
  default?: unknown;
  options?: string[];
  placeholder?: string;
  width?: number;
}

export interface TableSchema {
  columns: TableColumnDef[];
  rows?: Record<string, unknown>[];
  min_rows?: number;
  max_rows?: number;
  allow_add_row?: boolean;
  allow_delete_row?: boolean;
}

export interface ConfirmationContext {
  tool_name?: string;
  tool_arguments?: Record<string, unknown>;
  risk_level?: RiskLevel;
  category?: ConfirmationCategory;
  agent_id?: string;
  agent_name?: string;
  delegation_id?: string;
  timeout_seconds: number;
}

export interface ConfirmationRequest {
  confirmation_id: string;
  question: string;
  mode: ConfirmationMode;
  options?: ConfirmationOption[];
  table_schema?: TableSchema;
  context: ConfirmationContext;
  created_at: string;
}

export interface ConfirmationResponse {
  status: 'approved' | 'rejected' | 'modified';
  selected_options?: string[];
  user_input?: string;
  table_data?: Record<string, unknown>[];
}

export interface ConfirmationResolvedInfo {
  confirmation_id: string;
  status: ConfirmationStatus;
  selected_options?: string[];
  user_input?: string;
  table_data?: Record<string, unknown>[];
  resolved_at: string;
}

// ---- Agent API (external API / version management) ----

export interface AgentVersion {
  id: string;
  agent_id: string;
  version: string;
  changelog?: string | null;
  published_at: string;
  is_active: boolean;
}

export interface AgentApiDoc {
  can_publish?: boolean;
  api_enabled?: boolean;
  agent_id: string;
  agent_name: string;
  agent_description: string | null;
  agent_icon: string;
  model_name: string | null;
  streaming_enabled: boolean;
  thinking_enabled: boolean;
  tool_count: number;
  skill_count: number;
  has_published_version: boolean;
  latest_version: AgentVersion | null;
  base_url?: string;
}

// ---- Cron Jobs ----

export interface CronJob {
  channel_binding_id?: string | null;
  id: string;
  agent_id: string | null;
  model_id: string | null;
  name: string;
  cron_expr: string | null;
  run_at: string | null;
  message: string | null;
  task_config: Record<string, unknown>;
  channel_id: string | null;
  is_active: boolean;
  last_run_at: string | null;
}

export interface CronJobListResponse {
  items: CronJob[];
  total: number;
}

export interface CronJobRun {
  id: string;
  job_id: string;
  user_id: string;
  status: 'running' | 'success' | 'failed';
  session_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
  output: string | null;
  error: string | null;
  delivery_status: 'pending' | 'sent' | 'suppressed' | 'not_requested' | 'failed' | 'unknown';
  delivery_reason: string | null;
  delivery_error: string | null;
  /** 任务名（全任务记录接口 LEFT JOIN 填充；任务已删除时为 null） */
  job_name?: string | null;
}

export interface CronJobRunListResponse {
  items: CronJobRun[];
  total: number;
}

// ---- Pets (Codex-compatible) ----

export type PetVisibility = 'private' | 'tenant' | 'public' | 'official';

/** 宠物状态 → 精灵图行号映射；_row_frames 为每行有效帧数 */
export interface PetRowMapping {
  idle: number;
  think?: number;
  work?: number;
  wait?: number;
  celebrate?: number;
  sad?: number;
  sleep?: number;
  happy?: number;
  /** 拖拽奔跑动画：向右 / 向左（未配置时前端回退 Codex 行 1/2） */
  run_right?: number;
  run_left?: number;
  _row_frames?: number[];
}

export interface PetPackage {
  id: string;
  name: string;
  display_name: string;
  description: string | null;
  kind: string | null;
  owner_id: string;
  tenant_id: string;
  visibility: PetVisibility;
  status: string;
  manifest: Record<string, unknown>;
  row_mapping: PetRowMapping;
  default_agent_id?: string | null;
  actions?: Record<string, { name: string; state: string | null }>;
  frame_width: number;
  frame_height: number;
  col_count: number;
  row_count: number;
  created_at: string;
  spritesheet_url: string;
}

/** 宠物背后绑定的智能体简要信息（含生效层级） */
export interface PetAgentBrief {
  id: string;
  name: string;
  icon: string;
  /** instance(实例绑定) / package(包级默认) */
  level: 'instance' | 'package';
}

/** 动作目录条目（解析后的最终名称，含实例覆盖） */
export interface PetAction {
  row: number;
  name: string;
  state: string | null;
}

export interface UserPet {
  id: string;
  package_id: string;
  is_active: boolean;
  adopted_at: string;
  package: PetPackage;
  agent?: PetAgentBrief | null;
  actions?: PetAction[];
  state_mapping?: Record<string, number>;
}

export type PetMood =
  | 'idle'
  | 'think'
  | 'work'
  | 'wait'
  | 'celebrate'
  | 'sad'
  | 'sleep'
  | 'happy'
  | 'run_right'
  | 'run_left';

/** 会话当前处理状态（GET /api/sessions/{id}/status） */
export interface SessionStatus {
  session_id: string;
  is_running: boolean;
  label: string | null;
  tool: string | null;
  source: string | null;
  started_at: number | null;
}

/** 渠道（飞书等）触发的在跑任务（SSE 快照/增量事件载荷，与 GET /api/pets/active-tasks 调试端点同构） */
export interface PetActiveTask {
  session_id: string;
  label: string;
  tool: string | null;
  source: string;
  /** 渠道会话标识：同一渠道聊天（/new 换 session 仍相同），用于同会话只保留最新一条 */
  chat_key: string;
  /** 会话所属 Agent（点击任务条跳转会话页用） */
  agent_id: string;
  workspace_id: string;
  started_at: number;
}
