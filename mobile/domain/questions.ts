import type { Answer, Column, Question } from '../types/api.ts'

export type Row = Record<string, unknown>
export function emptyRow(columns: Column[]): Row {
  return Object.fromEntries(columns.map(c => [c.key, c.default ?? '']))
}
export function initialRows(question: Question) {
  const schema = question.table_schema
  const rows = (schema?.rows || []).map(row => ({ ...row }))
  if (schema) {
    const count = Math.min(1000, schema.min_rows ?? (rows.length ? 0 : 1))
    while (rows.length < count) rows.push(emptyRow(schema.columns))
  }
  return rows
}

export function answerFor(q: Question, input: string, choices: string[], rows: Row[]): Answer {
  const answer: Answer = { status: 'approved' }
  if (q.mode === 'free_input') {
    if (!input.trim()) throw new Error('请填写回复')
    answer.user_input = input.trim()
  } else if (q.mode === 'single_select' || q.mode === 'multi_select') {
    if (!choices.length) throw new Error('请选择选项')
    answer.selected_options = choices
  } else if (q.mode === 'table_input') {
    const schema = q.table_schema
    if (!schema?.columns.length || rows.length < (schema.min_rows ?? 0)) throw new Error('表格内容不完整')
    answer.table_data = rows.map(row => {
      const data = { ...row }
      for (const col of schema.columns) {
        const value = row[col.key]
        if (value == null || !String(value).trim()) {
          if (col.required) throw new Error('请填写' + col.title)
          continue
        }
        if (col.type === 'number') {
          if (!Number.isFinite(Number(value))) throw new Error(col.title + '需要填写数字')
          data[col.key] = Number(value)
        }
        if (col.type === 'date' && !/^\d{4}-\d{2}-\d{2}$/.test(String(value))) throw new Error('日期格式为 YYYY-MM-DD')
      }
      return data
    })
  } else if (q.mode === 'approve') {
    answer.selected_options = choices
  } else throw new Error('暂不支持此确认类型')
  return answer
}
