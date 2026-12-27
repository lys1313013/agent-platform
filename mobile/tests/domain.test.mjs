import test from 'node:test'
import assert from 'node:assert/strict'
import { eventDecoder } from '../domain/sse.ts'
import { mergeRoom, newTurn, reduce } from '../domain/events.ts'
import { initialRows, answerFor } from '../domain/questions.ts'
import { blocks } from '../domain/markdown.ts'

test('SSE handles UTF-8, CRLF, comments, percent signs, event names and partial last lines', () => {
  const s = ': ping\r\nevent: text_delta\r\ndata: {"content":\r\ndata: "进度 90% 🥳"}\r\n\r\ndata: {"type":"done"}'
  const bytes = new TextEncoder().encode(s)
  for (let step = 1; step < bytes.length + 1; step++) {
    const seen = []
    const decoder = eventDecoder(e => seen.push(e))
    for (let i = 0; i < bytes.length; i += step) decoder.push(bytes.slice(i, i + step))
    decoder.finish()
    assert.deepEqual(seen, [{ type: 'text_delta', content: '进度 90% 🥳' }, { type: 'done' }])
  }
})

test('replay ignores duplicates and treats authoritative final text as a replacement', () => {
  const turn = newTurn()
  reduce(turn, { type: 'run', id: 'r', status: 'running' })
  reduce(turn, { type: 'text_delta', sequence: 1, content: 'old' })
  reduce(turn, { type: 'text_delta', sequence: 1, content: 'old' })
  assert.equal(turn.content, 'old')
  reduce(turn, { type: 'tool_call', sequence: 2, id: 't', name: 'read' })
  reduce(turn, { type: 'tool_result', sequence: 3, tool_call_id: 't', status: 'ok', preview: 'done' })
  reduce(turn, { type: 'confirmation_required', sequence: 4, confirmation_id: 'q' })
  reduce(turn, { type: 'confirmation_required', sequence: 5, confirmation_id: 'q' })
  assert.equal(turn.questions.length, 1)
  reduce(turn, { type: 'confirmation_resolved', sequence: 6, confirmation_id: 'q' })
  assert.equal(turn.questions.length, 0)
  reduce(turn, { type: 'done', sequence: 7, content: 'final' })
  assert.equal(turn.ended, false)
  reduce(turn, { type: 'run_status', status: 'completed' })
  assert.equal(turn.ended, true)
  assert.equal(turn.content, 'final')
  assert.equal(turn.tools[0].result.status, 'ok')
})

test('older room pages cannot overwrite newer messages, active questions or run state', () => {
  const current = { id: 'r', revision: 5, tasks: [{ id: 'new' }], has_more: true,
    messages: [{ id: 'b', sequence: 2, content: 'new' }] }
  const page = { id: 'r', revision: 2, tasks: [], has_more: false,
    messages: [{ id: 'a', sequence: 1 }, { id: 'b', sequence: 2, content: 'old' }] }
  assert.equal(mergeRoom(current, page), current)
  const combined = mergeRoom(current, page, true)
  assert.deepEqual(combined.tasks, current.tasks)
  assert.equal(combined.messages[1].content, 'new')
  assert.equal(combined.messages.length, 2)
  assert.equal(mergeRoom(combined, { ...current, revision: 6 }).has_more, false)
})

test('five question modes, required fields and typed table data', () => {
  for (const mode of ['single_select', 'multi_select']) {
    assert.throws(() => answerFor({ mode }, '', [], []))
    assert.deepEqual(answerFor({ mode }, '', ['id'], []).selected_options, ['id'])
  }
  assert.equal(answerFor({ mode: 'approve' }, '', [], []).status, 'approved')
  assert.equal(answerFor({ mode: 'free_input' }, ' 好 ', [], []).user_input, '好')
  assert.throws(() => answerFor({ mode: 'free_input' }, ' ', [], []))
  const q = { mode: 'table_input', table_schema: { min_rows: 1, columns: [
    { key: 'qty', title: '数量', type: 'number', required: true }, { key: 'available', type: 'boolean', default: false },
  ] } }
  const rows = initialRows(q)
  assert.throws(() => answerFor(q, '', [], rows))
  rows[0].qty = 'test'
  assert.throws(() => answerFor(q, '', [], rows))
  rows[0].qty = '0'
  assert.deepEqual(answerFor(q, '', [], rows).table_data, [{ qty: 0, available: false }])
})

test('Markdown emits text, code and tables without executable HTML or automatic remote image loads', () => {
  const result = blocks('# 标题\n\n[点击](javascript:alert) ![照片](https://example.invalid/a.png)\n\n<script>test</script>\n\n```ts\nconst a = 2\n```\n\n|a|b|\n|---|---|\n|1|2|')
  assert.equal(result[0].kind, 'head')
  assert.equal(result[1].spans[0].link, undefined)
  assert.equal(result.find(b => b.kind === 'code').code, 'const a = 2')
  assert.deepEqual(result.at(-1).rows[1], ['1', '2'])
})
