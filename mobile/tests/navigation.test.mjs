import assert from 'node:assert/strict'
import test from 'node:test'
import { epoch, loadProfile, login, logout, profile, switchTenant } from '../services/http.ts'
import { agentPreview, rememberAgents } from '../stores/portal.ts'
import { useChat } from '../stores/chat.ts'
import { iconUri } from '../common/icons.ts'

globalThis.sessionStorage = { setItem() {}, removeItem() {} }
globalThis.uni = {
  base64ToArrayBuffer: value => Uint8Array.from(Buffer.from(value, 'base64')).buffer,
  reLaunch() {},
}
const agent = { id: 'a', name: 'Assistant', starter_prompts: null }
const respond = (req, data, statusCode = 200) => req.success({ statusCode, data })

async function enter() {
  const info = Buffer.from(JSON.stringify({ sub: 'u', exp: Date.now()/1000 + 3600 })).toString('base64url')
  uni.request = req => {
    if (req.url.endsWith('/login')) return respond(req, { access_token: 'mock.' + info + '.test', refresh_token: 'mock' })
    if (req.url.endsWith('/profile')) return respond(req, { tenant_id: 'one', tenant_role: 'member' })
    respond(req, {})
  }
  await login('u', 'test')
  await loadProfile()
  rememberAgents([agent])
}

test('fresh portal data opens a conversation synchronously and never crosses tenant or login boundaries', async () => {
  await enter()
  const previous = epoch.value
  const calls = []
  uni.request = req => { calls.push(req.url); respond(req, { tenant_id: 'two', tenant_role: 'member' }) }
  const chat = useChat(() => {})
  await chat.init('a', '')
  assert.equal(chat.agent.value, agent)
  assert.equal(chat.loading.value, false)
  assert.deepEqual(calls, [])
  await switchTenant('two')
  assert.notEqual(epoch.value, previous)
  assert.equal(agentPreview('a').item, undefined)
  rememberAgents([agent])
  profile.value = { ...profile.value, tenant_id: 'other' }
  assert.equal(agentPreview('a').item, undefined)
  logout()
  assert.equal(agentPreview('a').item, undefined)
})

test('a direct session link starts metadata, history and run requests together and still validates the agent', async () => {
  await enter()
  rememberAgents([])
  const pending = []
  uni.request = req => pending.push(req)
  const chat = useChat(() => {})
  const opening = chat.init('a', 's')
  assert.equal(pending.length, 3)
  const find = path => pending.find(r => r.url.includes(path))
  respond(find('/portal/agents/a'), agent)
  respond(find('/sessions/s?'), { title:'hidden', agent_id:'other', source:'chat', messages:[{id:'m'}] })
  respond(find('/chat/sessions/s/run'), null)
  await opening
  assert.deepEqual(chat.messages.value, [])
  assert.equal(chat.agent.value, null)
  assert.match(chat.error.value, /不可用/)
})

test('expired metadata renders while revalidating and is purged on access revocation', async t => {
  await enter()
  const later = Date.now() + 60_000
  t.mock.method(Date, 'now', () => later)
  let request
  uni.request = req => { request = req }
  const chat = useChat(() => {})
  const opening = chat.init('a', '')
  assert.equal(chat.loading.value, false)
  assert.equal(chat.agent.value, agent)
  assert.ok(request.url.endsWith('/portal/agents/a'))
  respond(request, {}, 403)
  await opening
  assert.equal(chat.agent.value, null)
  assert.equal(agentPreview('a').item, undefined)
  assert.equal(await chat.send({ message:'test', attachments:[] }), false)
})

const detail = id => ({
  id, agent_id: 'a', source: 'chat', title: 'title-' + id, has_more_messages: true,
  messages: [{ id: 'message-' + id, role: 'user', content: id }],
})

test('switching cancels late history and older-message effects, including errors', async () => {
  await enter()
  const deferred = []
  uni.request = req => {
    if (req.url.includes('before=') || req.url.includes('/sessions/slow?')) return deferred.push(req)
    const id = req.url.match(/sessions\/([a-z]+)\?/)?.[1]
    respond(req, id ? detail(id) : null)
  }
  const chat = useChat(() => {})
  await chat.init('a', 'first')
  const earlier = chat.older()
  const slow = chat.init('a', 'slow')
  assert.equal(chat.paging.value, false)
  assert.deepEqual(chat.messages.value, [])
  assert.equal(chat.title.value, '')
  assert.equal(chat.more.value, false)
  await chat.init('a', 'last')
  assert.equal(deferred.length, 2)
  respond(deferred[0], detail('first'))
  respond(deferred[1], {}, 403)
  await Promise.all([earlier, slow])
  assert.deepEqual(chat.messages.value, detail('last').messages)
  assert.equal(chat.title.value, 'title-last')
  assert.equal(chat.loading.value, false)
  assert.equal(chat.error.value, '')
  assert.equal(chat.agent.value, agent)
})

test('the editor, uploads and queue belong to one session and are discarded on denial or disposal', async () => {
  await enter()
  let revoked = false
  uni.request = req => {
    const id = req.url.match(/sessions\/([a-z]+)\?/)?.[1]
    respond(req, id ? { ...detail(id), browser_private: revoked && id === 'first' } : null)
  }
  const chat = useChat(() => {})
  await chat.init('a', 'first')
  chat.text.value = 'unfinished'
  chat.photos.value.push({ key: 'upload' })
  chat.queue.value.push({ message: 'next', attachments: [] })
  chat.warning.value = 'old status'
  chat.live.value = { role: 'assistant', content: 'old reply' }
  chat.questions.value = [{ confirmation_id: 'q' }]
  await chat.init('a', '')
  assert.equal(chat.text.value, '')
  assert.equal(chat.live.value, null)
  assert.equal(chat.warning.value, '')
  assert.deepEqual(chat.questions.value, [])
  assert.deepEqual(chat.photos.value, [])
  assert.deepEqual(chat.queue.value, [])
  chat.text.value = 'unsent'
  await chat.init('a', 'first')
  assert.equal(chat.text.value, 'unfinished')
  assert.equal(chat.photos.value[0].key, 'upload')
  assert.equal(chat.queue.value[0].message, 'next')
  revoked = true
  await chat.init('a', 'first')
  assert.match(chat.error.value, /不可用/)
  assert.equal(chat.title.value, '')
  assert.equal(chat.text.value, '')
  assert.deepEqual(chat.photos.value, [])
  assert.deepEqual(chat.queue.value, [])
  chat.dispose()
  await chat.init('a', '')
  assert.equal(chat.text.value, '')
})

test('reusing an icon avoids repeated native encoding and keeps palettes separate', () => {
  let conversions = 0
  uni.arrayBufferToBase64 = bytes => { conversions++; return Buffer.from(bytes).toString('base64') }
  const first = iconUri('right', '#000000', 'none')
  assert.equal(iconUri('right', '#000000', 'none'), first)
  assert.notEqual(iconUri('right', '#ffffff', 'none'), first)
  assert.equal(conversions, 2)
})
