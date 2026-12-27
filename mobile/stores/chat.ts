import { computed, ref, shallowRef } from 'vue'
import type { Agent, Answer, History, Message, Photo, Question, Run, Session } from '../types/api.ts'
import { api, ApiError, epoch, message } from '../services/http.ts'
import { isChatSession } from '../services/sessions.ts'
import { subscribe } from '../services/stream.ts'
import { liveMessage, newTurn, reduce } from '../domain/events.ts'
import { confirm, notice } from '../common/ui.ts'
import { agentPreview, conversationRevision, invalidatePortal } from './portal.ts'

export type Draft = { message: string; attachments: Photo[] }
export function useChat(scroll: () => void) {
  const agent = shallowRef<Agent | null>(null)
  const session = ref(''), title = ref(''), error = ref(''), warning = ref('')
  const archived = ref(false)
  const messages = shallowRef<Message[]>([]), live = shallowRef<Message | null>(null)
  const run = shallowRef<Run | null>(null), questions = shallowRef<Question[]>([])
  const loading = ref(true), paging = ref(false), more = ref(false)
  const streaming = ref(false), sending = ref(false), stopping = ref(false)
  const text = ref(''), photos = ref<Photo[]>([]), queue = ref<Draft[]>([])
  const drafts = new Map<string, Draft & { queue: Draft[] }>()
  const submitted = new Set<string>()
  const version = epoch.value
  let serial = 0, agentId = '', active = false
  let connection: ReturnType<typeof subscribe> | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let attempts = 0
  const current = (id: number) => active && serial === id && version === epoch.value
  async function history(before = '') {
    const key = session.value
    const detail = await api<History>('/sessions/' + key + '?message_limit=40' + (before ? '&before=' + before : ''))
    if (detail.id !== key || !isChatSession(detail, agentId)) throw new ApiError(403, '')
    return detail
  }

  function pause() {
    active = false
    serial++
    clearTimeout(timer)
    connection?.close()
    connection = null
    streaming.value = sending.value = stopping.value = paging.value = false
  }

  function clearConversation() {
    attempts = 0
    title.value = warning.value = text.value = ''
    archived.value = more.value = false
    messages.value = []
    live.value = null
    run.value = null
    questions.value = []
    photos.value = []
    queue.value = []
  }

  function dispose() {
    pause()
    drafts.clear()
    submitted.clear()
    clearConversation()
  }

  function denied(err: unknown) {
    if (!(err instanceof ApiError) || ![403, 404].includes(err.status)) return false
    invalidatePortal()
    pause()
    clearConversation()
    agent.value = null
    loading.value = false
    error.value = '对话已不可用，请返回智能体列表'
    return true
  }

  async function older() {
    if (!more.value || paging.value || !messages.value.length) return
    const id = serial
    paging.value = true
    try {
      const result = await history(messages.value[0].id)
      if (!current(id)) return
      messages.value = result.messages.concat(messages.value)
      more.value = result.has_more_messages
    } catch (err) { if (current(id) && !denied(err)) notice(err) }
    finally { if (id === serial) paging.value = false }
  }

  function recover() {
    streaming.value = true
    warning.value = '连接已断开，正在恢复对话…'
    clearTimeout(timer)
    timer = setTimeout(() => { void start(true) }, Math.min(12000, 900 * 2 ** Math.min(attempts++, 4)))
  }

  async function start(reconnecting = false) {
    pause()
    active = true
    const id = serial
    const preview = agentPreview(agentId)
    if (!agent.value && preview.item) agent.value = preview.item
    if (!reconnecting) loading.value = !agent.value || !!session.value
    else streaming.value = true
    error.value = ''
    try {
      // Never block a new chat on a second copy of the list entry. Direct
      // links and expired entries still fetch details, alongside history.
      const needsDetail = !agent.value || (!preview.fresh && !reconnecting)
      if (!session.value) {
        if (needsDetail) {
          const result = await api<Agent>('/portal/agents/' + agentId)
          if (current(id) && !session.value) agent.value = result
        }
        return
      }
      const [detail, latest, resolved] = await Promise.all([
        history(), api<Run | null>('/chat/sessions/' + session.value + '/run'),
        needsDetail ? api<Agent>('/portal/agents/' + agentId) : agent.value,
      ])
      if (!current(id)) return
      if (latest && latest.session_id !== session.value) throw new ApiError(403, '')
      agent.value = resolved
      title.value = detail.title || ''
      archived.value = !!detail.is_archived
      more.value = detail.has_more_messages
      run.value = latest
      messages.value = detail.messages
      live.value = null
      if (latest?.status !== 'running') questions.value = []
      warning.value = ''
      if (latest?.status === 'running') {
        // A replay starts at zero. Remove any partially persisted assistant reply.
        messages.value = detail.messages.filter(m => m.id !== latest.assistant_message_id)
        watchRun('/chat/runs/' + latest.id + '/events?after=0', null)
      } else {
        streaming.value = false
        if (reconnecting) warning.value = '已同步最新记录，请核对消息是否发送成功'
      }
      scroll()
    } catch (err) {
      if (!current(id) || denied(err)) return
      if (reconnecting) recover()
      else error.value = message(err)
    } finally { if (id === serial) loading.value = false }
  }

  function init(agentKey: string, sessionKey: string) {
    if (agentId !== agentKey) {
      dispose()
      agent.value = null
    } else if (session.value !== sessionKey) {
      // The empty key is the unsubmitted new chat. A session created by send()
      // takes over the active editor without leaving a copy under that key.
      if (text.value || photos.value.length || queue.value.length) {
        drafts.set(session.value, { message: text.value, attachments: photos.value, queue: queue.value })
      }
      clearConversation()
      const draft = drafts.get(sessionKey)
      if (draft) {
        drafts.delete(sessionKey)
        text.value = draft.message
        photos.value = draft.attachments
        queue.value = draft.queue
      }
    }
    agentId = agentKey
    session.value = sessionKey
    return start()
  }

  async function send(draft: Draft) {
    if (!current(serial) || sending.value || loading.value || !agent.value || error.value) return false
    if (streaming.value) {
      queue.value.push(draft)
      return true
    }
    const id = serial
    sending.value = true
    const outgoing = { id: 'outgoing-' + Date.now(), role: 'user', content: draft.message, attachments: draft.attachments }
    let started = false
    messages.value = [...messages.value, outgoing]
    scroll()
    try {
      if (!session.value) {
        const created = await api<Session>('/sessions', 'POST', { agent_id: agentId, title: draft.message.slice(0, 100) || '图片消息' })
        if (version === epoch.value) conversationRevision.value++
        if (!current(id)) return false
        session.value = created.id
        title.value = created.title || ''
      }
      run.value = null
      watchRun('/chat/stream', { session_id: session.value, agent_id: agentId, ...draft }, draft)
      started = true
      return true
    } catch (err) {
      if (current(id) && !denied(err)) notice(err)
      return false
    } finally {
      if (!started) messages.value = messages.value.filter(m => m !== outgoing)
      if (id === serial) sending.value = false
    }
  }

  function watchRun(path: string, body: object | null, outgoing?: Draft) {
    const id = serial
    streaming.value = true
    const turn = newTurn()
    warning.value = ''
    let frame: ReturnType<typeof setTimeout> | undefined
    function paint() {
      frame = undefined
      if (!current(id)) return
      live.value = liveMessage(turn)
      questions.value = turn.questions.filter(q => !submitted.has(q.confirmation_id))
      scroll()
    }
    const stream = subscribe(path, body, event => {
      if (!current(id)) return
      if (event.type === 'access_revoked') { denied(new ApiError(403, '')); return }
      if (event.type === 'session_title') title.value = String(event.title)
      if (event.type === 'session_title' || (event.type === 'run' && body)) conversationRevision.value++
      reduce(turn, event)
      if (turn.run) run.value = turn.run
      if (event.sequence) attempts = 0
      if (!frame) frame = setTimeout(paint, 60)
    })
    connection = stream
    void stream.result.then(async () => {
      if (!current(id)) return
      clearTimeout(frame)
      if (!turn.ended) {
        paint()
        recover()
        return
      }
      streaming.value = false
      live.value = null
      questions.value = []
      if (turn.done && (turn.content || turn.tools.length)) messages.value = [...messages.value, liveMessage(turn)]
      warning.value = turn.error
      if (turn.run && turn.run.status !== 'completed') {
        const detail = await history()
        if (!current(id)) return
        messages.value = detail.messages
        more.value = detail.has_more_messages
      }
      scroll()
      if (turn.done && !turn.error && (!turn.run || turn.run.status === 'completed') && queue.value.length) {
        const next = queue.value.shift()!
        if (!await send(next) && current(id)) queue.value.unshift(next)
      }
    }).catch(err => {
      clearTimeout(frame)
      if (!current(id) || denied(err)) return
      if (err instanceof ApiError && body && !turn.run) {
        if (outgoing) {
          messages.value = messages.value.slice(0, -1)
          queue.value.unshift(outgoing)
        }
        streaming.value = false
        live.value = null
        warning.value = message(err)
      } else recover()
    })
  }

  async function stop() {
    if (stopping.value || !run.value || !streaming.value) return
    const id = serial
    stopping.value = true
    try {
      const next = await api<Run>('/chat/runs/' + run.value.id + '/stop', 'POST')
      if (current(id) && streaming.value && run.value?.id === next.id) run.value = next
    } catch (err) { if (current(id) && !denied(err)) notice(err) }
    finally { if (id === serial) stopping.value = false }
  }
  async function resume() {
    const last = run.value
    const id = serial
    if (!last?.can_resume || streaming.value || sending.value || last.uncertain_tools.length) return
    if (await confirm('继续上次任务', '将从已保存的进度继续执行。', '继续') && current(id) && run.value === last && !streaming.value) {
      run.value = null
      watchRun('/chat/runs/' + last.id + '/resume', {})
    }
  }
  async function respond(q: Question, answer: Answer) {
    const id = serial
    const result = await api<{ success: boolean; message?: string }>('/confirmations/' + encodeURIComponent(q.confirmation_id) + '/respond', 'POST', answer)
    if (!current(id)) return
    if (!result.success) throw new Error(result.message || '提交失败')
    submitted.add(q.confirmation_id)
    questions.value = questions.value.filter(item => item.confirmation_id !== q.confirmation_id)
  }
  return { init, start, pause, dispose, older, agent, session, title, archived, error, warning, messages, live, run, questions, text, photos,
    loading, paging, more, streaming, sending, stopping, send, stop, resume, respond, queue,
    canStop: computed(() => run.value?.status === 'running' && !run.value.stop_requested) }
}
