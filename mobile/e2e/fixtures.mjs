const user = '11111111-1111-4111-8111-111111111111'
const tenant = '22222222-2222-4222-8222-222222222222'
const second = '33333333-3333-4333-8333-333333333333'
const agent = {
  id: 'a', name: '小智助手', icon: 'robot', description: '整理想法、提炼要点，也可以帮你规划一天。',
  welcome_message: '你好，今天想一起完成什么？', starter_prompts: [{ label: '制定一份学习计划' }, { label: '帮我整理会议纪要' }],
}
const agents = [
  agent, { id: 'b', name: '代码助手', icon: 'code', description: '理解代码，排查开发问题。' },
  { id: 'c', name: '阅读伙伴', icon: 'book', description: null, welcome_message: null, starter_prompts: null },
]
const session = { id: 's', source: 'chat', agent_id: 'a', title: '项目进展', is_archived: false, is_pinned: false, updated_at: '2026-12-01T12:00:00Z' }
const run = { id: 'r', session_id: 's', assistant_message_id: 'm', status: 'running', uncertain_tools: [] }
const room = { id: 'room', title: '周末计划', goal: '讨论出行', messages: [], members: [{ name: '小智助手', available: true, is_active: true, id: 'member' }], tasks: [], runs: [], revision: 1, updated_at: session.updated_at }
const question = { confirmation_id: 'q', question: '是否继续？', mode: 'approve' }
const answer = '## 计划要点\n\n先学习 **基础知识**，然后完成练习。\n\n```js\nconst day = 1\n```\n\n| 周次 | 内容 |\n|---|---|\n| 第一周 | 基础 |'
function sse(route, events) {
  return route.fulfill({ contentType: 'text/event-stream', body: events.map(e => 'data: ' + JSON.stringify(e) + '\n\n').join('') })
}

export async function fixture(page, mode = '') {
  const result = { requests: [], errors: [], tenant, second, user, agent, run, room, session }
  let current = tenant, answered = false, sent = false, stopped = false
  const payload = Buffer.from(JSON.stringify({ sub: user, exp: Math.floor(Date.now()/1000) + 3600 })).toString('base64url')
  page.on('pageerror', e => result.errors.push(e.message))
  await page.route('**/api/**', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname.slice(4)
    const body = req.postData() && req.headers()['content-type']?.includes('application/json') ? req.postDataJSON() : {}
    result.requests.push({ path, method: req.method(), headers: req.headers(), body, query: url.search })
    const ok = json => route.fulfill({ json })
    if (path === '/auth/login' || path === '/auth/register' || path === '/auth/refresh') return ok({ access_token: 'mock.' + payload + '.test', refresh_token: 'mock' })
    if (path === '/auth/logout') return ok({})
    if (path === '/settings/active-tenant') current = body.tenant_id
    if (path === '/settings/profile' || path === '/settings/active-tenant') return ok({
      username: '林一', email: 'lin@example.invalid', tenant_id: current, tenant_role: 'member', tenant_name: current === tenant ? '个人空间' : '工作空间',
    })
    if (path === '/settings/tenants') return ok([tenant, second].map(id => ({ id, is_active: true, name: id === tenant ? '个人空间' : '工作空间', is_current: id === current })))
    if (path === '/portal/agents') return ok(current === tenant ? agents : agents.slice(1))
    const detail = agents.find(a => path === '/portal/agents/' + a.id)
    if (detail) return ok(detail)
    if (path === '/sessions') return ok(req.method() === 'POST' ? { ...session, title: body.title } : [session, { ...session, id: 'x', title: '私密', browser_private: true }])
    if (path === '/sessions/s') {
      const messages = [{ id: 'u', role: 'user', content: '历史消息' }]
      if (mode === 'reasoning') messages.push({
        id: 'answer', role: 'assistant', content: '历史回复', attachments: null,
        reasoning: [{ content: '只有思考，没有工具调用' }], tool_calls: null,
      })
      return ok({ ...session, messages, has_more_messages: false })
    }
    if (path === '/chat/sessions/s/run') {
      if (stopped) return ok({ ...run, status: 'stopped', can_resume: true })
      return ok(['replay', 'stop', 'revoked'].includes(mode) && !answered ? run : null)
    }
    if (path === '/chat/runs/r/stop') {
      stopped = true
      return ok({ ...run, stop_requested: true })
    }
    if (path === '/chat/runs/r/resume') return sse(route, [
      { ...run, type: 'run', id: 'r2' }, { type: 'done', content: '继续执行成功' },
      { ...run, type: 'run_status', id: 'r2', status: 'completed' },
    ])
    if (path === '/chat/runs/r/events') {
      if (mode === 'stop') return sse(route, [{ type: 'run', ...run }])
      if (mode === 'revoked') return sse(route, [{ type: 'access_revoked' }])
      return sse(route, [{ type: 'run', ...run }, { type: 'confirmation_required', sequence: 1, ...question }])
    }
    if (path === '/confirmations/q/respond') { answered = true; return ok({ success: true }) }
    if (path === '/chat/attachments') return ok({ key: 'test-photo', url: '/test.png', size: 3, filename: 'test.png', mime: 'image/png' })
    if (path === '/chat/stream') {
      if (mode === 'disconnect') return sse(route, [{ type: 'run', ...run }])
      if (mode === 'reject') return route.fulfill({ status: 401, json: { detail: 'Expired' } })
      return sse(route, [
        { type: 'run', ...run }, { type: 'thinking', sequence: 1, content: '正在分析' },
        { type: 'tool_call', sequence: 2, id: 'call', name: 'read_notes' },
        { type: 'tool_result', sequence: 3, tool_call_id: 'call', status: 'ok', preview: '已找到笔记' },
        { type: 'text_delta', sequence: 4, content: '计划' }, { type: 'done', sequence: 5, message_id: 'm', content: answer },
        { type: 'run_status', ...run, status: 'completed' },
      ])
    }
    if (path === '/rooms') return ok(req.method() === 'POST' ? room : [room])
    if (path === '/rooms/room') return ok(room)
    if (path === '/rooms/room/runs') { sent = true; return ok({ run_id: 'rr' }) }
    if (path === '/rooms/room/events') {
      await new Promise(resolve => setTimeout(resolve, 150))
      return sse(route, sent ? [{ type: 'snapshot', room: { ...room, revision: 2, messages: [{ id: 'm', sequence: 1, role: 'assistant', name: '小智助手', content: '聊天室回复' }] } }] : [])
    }
    if (path === '/cron-jobs') return ok({ items: [{ id: 'j', name: '晨间简报', is_active: true, cron_expr: '0 8 * * *' }], total: 1 })
    if (path === '/cron-jobs/runs') return ok({ items: [{ id: 'l', job_name: '晨间简报', status: 'success', output: '今日简报已完成' }], total: 1 })
    if (path === '/skills') return ok({ items: [{ id: 'k', name: '出行规划', content: '路线建议', version: 1, is_active: true }], total: 1 })
    result.errors.push('unexpected ' + path)
    return route.fulfill({ status: 404, json: {} })
  })
  return result
}
export async function signIn(page) {
  await page.goto('/')
  await page.locator('input').nth(0).fill('lin')
  await page.locator('input').nth(1).fill('test-password')
  await page.getByText('登录', { exact: true }).click()
  await page.getByText('小智助手', { exact: true }).first().waitFor()
}
