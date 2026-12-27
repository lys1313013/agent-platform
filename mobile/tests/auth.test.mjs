import test from 'node:test'
import assert from 'node:assert/strict'
import { api, changeServer, defaultServer, login, loadProfile, logout, normalizeServer, profile, restore, server, signedIn, switchTenant } from '../services/http.ts'

const encoded = (sub, seconds = 3600) => ({
  access_token: 'mock.' + Buffer.from(JSON.stringify({ sub, exp: Date.now()/1000 + seconds })).toString('base64url') + '.test',
  refresh_token: 'mock',
})
const respond = (request, data, statusCode = 200) => request.success({ statusCode, data })

globalThis.sessionStorage = { setItem() {}, removeItem() {} }
const storage = new Map()
globalThis.uni = {
  getStorageSync: key => storage.get(key),
  setStorageSync: (key, value) => storage.set(key, value),
  removeStorageSync: key => storage.delete(key),
  base64ToArrayBuffer: value => Uint8Array.from(Buffer.from(value, 'base64')).buffer,
  reLaunch() {},
}

test('native server addresses are scoped to an API and allow HTTP only for local development', () => {
  assert.equal(normalizeServer(' agent.aiolife.top '), 'https://agent.aiolife.top/api')
  assert.equal(normalizeServer('https://test.invalid/'), 'https://test.invalid/api')
  assert.equal(normalizeServer('http://10.0.2.2:8100/api/'), 'http://10.0.2.2:8100/api')
  for (const url of ['', 'http://test.invalid', 'http://localhost.example.com', 'https://user:pass@example.com', 'https://test.invalid?q=a',
    'invalid address', 'https://test.invalid/../admin', 'https://test.invalid:99999', 'https://bad..host']) {
    assert.throws(() => normalizeServer(url))
  }
})

test('first launch uses the platform API, remembers overrides and clears them on reset', async () => {
  restore()
  assert.equal(server(), 'https://agent.aiolife.top/api')
  const calls = []
  uni.request = r => {
    calls.push(r)
    respond(r, r.url.endsWith('logout') ? {} : encoded('u'))
  }
  await login('lin', 'test')
  assert.equal(calls[0].url, 'https://agent.aiolife.top/api/auth/login')
  changeServer('agent.aiolife.top/')
  assert.equal(signedIn.value, true)
  assert.throws(() => changeServer('http://insecure.invalid'))
  assert.equal(signedIn.value, true)
  changeServer('https://custom.invalid/platform')
  assert.equal(signedIn.value, false)
  assert.equal(calls[1].url, defaultServer + '/auth/logout')
  assert.deepEqual(JSON.parse(calls[1].data), { refresh_token: 'mock' })
  assert.equal(storage.get('aio.mobile.server'), 'https://custom.invalid/platform/api')
  restore()
  assert.equal(server(), 'https://custom.invalid/platform/api')
  await login('new', 'test', 'lin@example.invalid')
  assert.equal(calls[2].url, 'https://custom.invalid/platform/api/auth/register')
  assert.equal(calls[2].header.Authorization, undefined)
  changeServer(defaultServer)
  assert.equal(calls[3].url, 'https://custom.invalid/platform/api/auth/logout')
  assert.equal(storage.size, 0)
  restore()
  assert.equal(server(), defaultServer)
})

test('an older saved address survives upgrade and a late login cannot bind to a different service', async () => {
  storage.set('aio.mobile.server', 'http://127.0.0.1:8100/api')
  restore()
  assert.equal(server(), 'http://127.0.0.1:8100/api')
  let pending
  uni.request = r => { pending = r }
  const delayed = login('lin', 'test')
  changeServer(defaultServer)
  respond(pending, encoded('u'))
  await assert.rejects(delayed, /已变化/)
  assert.equal(signedIn.value, false)
  assert.equal(server(), defaultServer)
})

test('concurrent reads share one refresh, tenant switches reject stale data', async () => {
  let renewals = 0
  const headers = []
  let stale
  uni.request = r => {
    if (r.url.endsWith('/login')) return respond(r, encoded('a', 2))
    if (r.url.endsWith('/refresh')) {
      renewals++
      return setTimeout(() => respond(r, encoded('a')), 5)
    }
    if (r.url.endsWith('/late')) { stale = r; return }
    if (r.url.endsWith('/profile')) return respond(r, { tenant_id: 'old' })
    if (r.url.endsWith('/active-tenant')) return respond(r, { tenant_id: 'new' })
    headers.push(r.header)
    respond(r, [])
  }
  await login('a', 'test')
  await Promise.all([loadProfile(), api('/settings/tenants')])
  assert.equal(renewals, 1)
  const delayed = api('/late')
  await switchTenant('new')
  respond(stale, ['old data'])
  await assert.rejects(delayed, /已变化/)
  await api('/portal/agents')
  assert.equal(headers.at(-1)['X-Expected-Tenant-ID'], 'new')
  assert.equal(headers.at(-1)['X-Expected-User-ID'], 'a')
  logout()
})

test('a late refresh cannot replace the next user', async () => {
  let pending
  uni.request = r => {
    if (r.url.endsWith('/login')) {
      const name = JSON.parse(r.data).username_or_email
      return respond(r, encoded(name, name === 'old' ? 1 : 3600))
    }
    if (r.url.endsWith('/refresh')) { pending = r; return }
    if (r.url.endsWith('/profile')) return respond(r, { username: r.header['X-Expected-User-ID'] })
    respond(r, {})
  }
  await login('old', 'test')
  const delayed = api('/late')
  logout()
  await login('new', 'test')
  respond(pending, encoded('old'))
  await assert.rejects(delayed)
  await loadProfile()
  assert.equal(profile.value.username, 'new')
  assert.equal(signedIn.value, true)
  logout()
})
