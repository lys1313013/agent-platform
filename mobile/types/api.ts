// Only consumer-facing wire fields. Management schemas stay in the desktop client.
export type Pair = { access_token: string; refresh_token: string }
export type Profile = {
  username: string; email: string; display_name: string | null
  tenant_id: string; tenant_name: string; tenant_role: string | null
}
export type Tenant = { id: string; name: string; is_active: boolean; is_current: boolean }
export type Agent = {
  id: string; name: string; description: string | null; icon: string
  welcome_message: string | null; starter_prompts: { label: string; icon: string }[] | null
}
export type Session = {
  id: string; title: string | null; agent_id: string | null; updated_at: string
  is_pinned: boolean; is_archived: boolean; source: string; browser_private?: boolean
}
export type Photo = { key: string; url: string; filename: string; mime: string; size: number }
export type Tool = {
  id: string; name: string; arguments?: Record<string, unknown>
  result?: { status: string; preview?: string }
}
export type Message = {
  id: string; role: string; content: string | null; name?: string | null
  attachments?: Photo[] | null; reasoning?: { content: string }[] | null
  tool_calls?: Tool[] | null; status?: string
}
export type History = Session & { messages: Message[]; has_more_messages: boolean }
export type Run = {
  id: string; status: string; session_id: string; assistant_message_id: string
  can_resume: boolean; stop_requested: boolean; uncertain_tools: string[]
}
export type Column = {
  key: string; title: string; type?: string; required?: boolean; default?: unknown
  placeholder?: string; options?: string[]
}
export type Question = {
  confirmation_id: string; question: string
  mode: 'approve' | 'free_input' | 'multi_select' | 'single_select' | 'table_input'
  options?: { id: string; label: string; description?: string; preview?: string }[]
  context?: { risk_level?: string; tool_name?: string; tool_arguments?: object; agent_name?: string }
  table_schema?: {
    columns: Column[]; rows?: Record<string, unknown>[]; allow_add_row?: boolean
    allow_delete_row?: boolean; min_rows?: number; max_rows?: number
  }
}
export type Answer = {
  status: 'approved' | 'rejected' | 'modified'
  selected_options?: string[]; user_input?: string; table_data?: Record<string, unknown>[]
}
export type Room = {
  id: string; title: string; goal: string; updated_at: string; revision: number
  is_pinned: boolean; is_archived: boolean; default_member_id: string | null
}
export type RoomDetail = Room & {
  members: { id: string; name: string; available: boolean; is_active: boolean }[]
  messages: (Message & { sequence: number })[]; has_more: boolean
  runs: { id: string; status: string; error?: string; stop_requested: boolean }[]
  tasks: { id: string; status: string; error?: string; confirmation?: Question; response_submitted: boolean }[]
}
export type Job = {
  id: string; name: string; message: string | null; is_active: boolean
  cron_expr: string | null; run_at: string | null; last_run_at: string | null
}
export type RecordItem = {
  id: string; started_at: string; job_name?: string; status: string; output?: string; error?: string
}
export type Skill = {
  id: string; name: string; description?: string; content?: string; version: number
  is_active: boolean; verification?: { status?: string }; files?: { path: string }[]
}
export type Page<T> = { items: T[]; total: number }
