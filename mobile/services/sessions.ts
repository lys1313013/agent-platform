import type { Session } from '../types/api.ts'
import { api } from './http.ts'

export function listSessions(offset: number, keyword: string, agentId = '') {
  const agent = agentId ? '&agent_id=' + encodeURIComponent(agentId) : ''
  return api<Session[]>('/sessions?source=chat&pinned_first=true&search=' + encodeURIComponent(keyword.trim())
    + agent + '&limit=30&offset=' + offset)
}

export function isChatSession(row: Session, agentId = '') {
  return !!row.agent_id && (!agentId || row.agent_id === agentId) && row.source === 'chat' && !row.browser_private
}
