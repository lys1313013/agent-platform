import type { Message, Question, RoomDetail, Run, Tool } from '../types/api.ts'
import type { StreamEvent } from './sse.ts'

export function newTurn() {
  return {
    last: 0, run: null as Run | null, ended: false, done: false, error: '',
    questions: [] as Question[], thinking: '', tools: [] as Tool[], content: '', id: 'live',
  }
}

type Turn = ReturnType<typeof newTurn>
export function reduce(turn: Turn, event: StreamEvent) {
  if (typeof event.sequence === 'number') {
    if (event.sequence <= turn.last) return
    turn.last = event.sequence
  }
  const content = String(event.content || '')
  switch (event.type) {
    case 'run':
    case 'run_status':
      turn.run = event as unknown as Run
      if (event.type === 'run_status') {
        turn.ended = true
        turn.questions = []
      }
      break
    case 'thinking': turn.thinking += content; break
    case 'text_delta': turn.content += content; break
    case 'text':
    case 'command_result': turn.content = content; break
    case 'tool_call': turn.tools.push(event as unknown as Tool); break
    case 'delegation_start':
      turn.tools.push({ id: String(event.delegation_id), name: '委派给 ' + event.child_agent_name, arguments: { task: event.task } })
      break
    case 'delegation_end':
    case 'tool_result': {
      const call = turn.tools.find(t => t.id === (event.type === 'tool_result' ? event.tool_call_id : event.delegation_id))
      if (call) call.result = { status: String(event.status), preview: String(event.preview || event.result_preview || event.error || '') }
      break
    }
    case 'confirmation_required':
      if (!turn.questions.some(q => q.confirmation_id === event.confirmation_id)) turn.questions.push(event as unknown as Question)
      break
    case 'confirmation_resolved':
      turn.questions = turn.questions.filter(q => q.confirmation_id !== event.confirmation_id)
      break
    case 'done':
      turn.done = true
      turn.id = String(event.message_id || turn.id)
      if (typeof event.content === 'string') turn.content = event.content
      if (!turn.tools.length && Array.isArray(event.tool_calls)) turn.tools = event.tool_calls
      if (!turn.run) turn.ended = true
      break
    case 'error':
      turn.error = String(event.message || '本次对话失败')
      if (!turn.run) turn.ended = true
      break
  }
}

export function liveMessage(turn: Turn): Message {
  return { id: turn.id, role: 'assistant', content: turn.content, tool_calls: [...turn.tools],
    reasoning: turn.thinking ? [{ content: turn.thinking }] : [] }
}

export function mergeRoom(current: RoomDetail | null, next: RoomDetail, earlier = false): RoomDetail {
  if (!current || current.id !== next.id) return next
  if (!earlier && next.revision < current.revision) return current
  const [first, last] = earlier ? [next, current] : [current, next]
  const map = new Map(first.messages.map(m => [m.id, m]))
  for (const message of last.messages) map.set(message.id, message)
  const keepCursor = current.messages[0]?.sequence < next.messages[0]?.sequence
  return { ...last, messages: [...map.values()].sort((a, b) => a.sequence - b.sequence),
    has_more: !earlier && keepCursor ? current.has_more : next.has_more }
}
