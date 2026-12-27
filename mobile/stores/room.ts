import { computed, ref, shallowRef } from 'vue'
import type { Question, RoomDetail, Answer } from '../types/api.ts'
import { mergeRoom } from '../domain/events.ts'
import { api, ApiError, epoch, message } from '../services/http.ts'
import { subscribe } from '../services/stream.ts'
import { notice } from '../common/ui.ts'
import type { Draft } from './chat.ts'
import { conversationRevision } from './portal.ts'

// Only an idempotency identifier. It carries no identity or authorization.
function requestId() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const n = Math.floor(Math.random() * 16)
    return (c === 'x' ? n : (n & 3) | 8).toString(16)
  })
}

export function useRoom(scroll: () => void) {
  const room = shallowRef<RoomDetail | null>(null)
  const loading = ref(true), error = ref(''), warning = ref(''), target = ref('')
  const sending = ref(false), stopping = ref(false), paging = ref(false)
  const version = epoch.value
  let serial = 0, roomId = '', retryKey = '', retryId = ''
  let timer: ReturnType<typeof setTimeout> | undefined
  let connection: ReturnType<typeof subscribe> | null = null
  const current = (id: number) => id === serial && epoch.value === version
  const active = computed(() => room.value?.runs.find(r => ['queued', 'running', 'stopping'].includes(r.status)))
  const questions = computed(() => (room.value?.tasks || []).flatMap(t =>
    t.status === 'waiting_user' && !t.response_submitted && t.confirmation ? [t.confirmation] : []))
  function pause() {
    serial++
    connection?.close()
    connection = null
    clearTimeout(timer)
    sending.value = stopping.value = paging.value = false
  }
  function denied(err: unknown) {
    if (!(err instanceof ApiError) || ![403, 404].includes(err.status)) return false
    pause()
    room.value = null
    loading.value = false
    error.value = '聊天室已不可用，请返回对话列表'
    return true
  }
  function watchRoom(id: number) {
    if (!current(id) || !room.value) return
    const stream = subscribe('/rooms/' + roomId + '/events?after_revision=' + room.value.revision, null, event => {
      if (!current(id)) return
      if (event.type === 'access_revoked') denied(new ApiError(403, ''))
      if (event.type !== 'snapshot') return
      room.value = mergeRoom(room.value, event.room as RoomDetail)
      warning.value = ''
      scroll()
    })
    connection = stream
    void stream.result.then(() => {
      if (current(id)) timer = setTimeout(() => watchRoom(id), 250)
    }).catch(err => {
      if (!current(id) || denied(err)) return
      warning.value = '连接已断开，正在恢复聊天室…'
      timer = setTimeout(() => { void start(roomId) }, 2000)
    })
  }
  async function start(key: string) {
    pause()
    roomId = key
    const id = serial
    error.value = ''
    loading.value = !room.value
    try {
      const detail = await api<RoomDetail>('/rooms/' + key)
      if (!current(id)) return
      room.value = mergeRoom(room.value, detail)
      warning.value = ''
      watchRoom(id)
      scroll()
    } catch (err) {
      if (current(id) && !denied(err)) { error.value = message(err); warning.value = '' }
    } finally { if (current(id)) loading.value = false }
  }
  async function older() {
    if (paging.value || !room.value?.has_more) return
    const id = serial
    paging.value = true
    try {
      const page = await api<RoomDetail>('/rooms/' + roomId + '?before=' + room.value.messages[0].sequence)
      if (current(id)) room.value = mergeRoom(room.value, page, true)
    } catch (err) { if (current(id) && !denied(err)) notice(err) }
    finally { if (current(id)) paging.value = false }
  }
  async function send(draft: Draft) {
    if (sending.value || !room.value || active.value || error.value) return false
    const id = serial
    const selected = target.value
    const mode = selected === '*' ? 'all' : selected ? 'mentions' : 'default'
    const data = { ...draft, mode, member_ids: mode === 'mentions' ? [selected] : [] }
    const key = JSON.stringify(data)
    if (key !== retryKey) { retryKey = key; retryId = requestId() }
    sending.value = true
    try {
      await api('/rooms/' + roomId + '/runs', 'POST', { ...data, request_id: retryId })
      if (version === epoch.value) conversationRevision.value++
      if (!current(id)) return false
      retryKey = ''
      return true
    } catch (err) {
      if (current(id) && !denied(err)) notice(err)
      return false
    } finally { if (current(id)) sending.value = false }
  }
  async function stop() {
    if (stopping.value || !active.value) return
    const id = serial
    stopping.value = true
    try { await api('/rooms/' + roomId + '/runs/' + active.value.id + '/stop', 'POST') }
    catch (err) { if (current(id) && !denied(err)) notice(err) }
    finally { if (current(id)) stopping.value = false }
  }
  async function respond(q: Question, answer: Answer) {
    const id = serial
    const task = room.value?.tasks.find(t => t.confirmation?.confirmation_id === q.confirmation_id)
    if (!task) throw new Error('确认已失效')
    await api('/rooms/' + roomId + '/tasks/' + task.id + '/respond', 'POST', { ...answer, confirmation_id: q.confirmation_id })
    if (current(id) && room.value) {
      room.value = { ...room.value, tasks: room.value.tasks.map(t => t.id === task.id ? { ...t, response_submitted: true } : t) }
    }
  }
  return { start, pause, room, target, questions, active, error, warning, loading, paging, sending, stopping, older, send, stop, respond }
}
