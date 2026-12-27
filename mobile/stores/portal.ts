import { ref, watch } from 'vue'
import { epoch, ownerKey } from '../services/http.ts'
import type { Agent } from '../types/api.ts'
import { listFreshMs } from './list.ts'

// Portal list and detail return the same display fields. Never cache conversations,
// credentials or permissions here. The server authorizes each session and run.
const agents = new Map<string, Agent>()
let owner = '', fetchedAt = 0
export const conversationRevision = ref(0)
export const catalogRevision = ref(0)

export function rememberAgents(rows: Agent[]) {
  agents.clear()
  owner = ownerKey()
  fetchedAt = Date.now()
  for (const agent of rows) agents.set(agent.id, agent)
}

export function agentPreview(id: string) {
  const item = owner === ownerKey() ? agents.get(id) : undefined
  return { item, fresh: !!item && Date.now() - fetchedAt < listFreshMs }
}

export function invalidatePortal() {
  agents.clear()
  catalogRevision.value++
  conversationRevision.value++
}

watch(epoch, invalidatePortal, { flush: 'sync' })
