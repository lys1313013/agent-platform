import { shallowRef, ref } from 'vue'
import type { Pair, Profile, Photo } from '../types/api.ts'

type Method = 'GET' | 'POST' | 'PATCH' | 'DELETE' | 'PUT'
type Headers = Record<string, string>
export const profile = shallowRef<Profile | null>(null)
export const signedIn = ref(false)
export const home = '/pages/home/index'
export const epoch = ref(0)
export let web = false
// #ifdef WEB
web = typeof window !== 'undefined'
// #endif
const key = 'agent-platform.mobile.auth.v1'
const serverKey = 'agent-platform.mobile.server'
export const defaultServer = 'https://agent.aiolife.top/api'
const selectedServer = ref(web ? '/api' : defaultServer)
// A session stays bound to the server that issued its tokens, including on logout.
let base = selectedServer.value
let pair: Pair | null = null
let refreshing: Promise<void> | null = null
let identity = { sub: '', exp: 0 }

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export function message(err: unknown) {
  return err instanceof Error ? err.message : '连接失败，请稍后重试'
}

export function errorFor(status: number, data: unknown) {
  const detail = (data as { detail?: string | { message?: string } | { msg?: string }[] })?.detail
  const text = typeof detail === 'string' ? detail : Array.isArray(detail) ? detail[0]?.msg : detail?.message
  const labels: Record<string, string> = {
    'Invalid credentials': '用户名或密码错误',
    'Username or email already registered': '用户名或邮箱已注册',
    'Agent not found': '智能体不存在或不可用',
    'Session not found': '对话不存在或无权访问',
  }
  return new ApiError(status, text ? (labels[text] || text) : '请求失败（' + status + '）')
}

export function server() {
  return selectedServer.value
}

export function normalizeServer(value: string) {
  const raw = value.trim().replace(/\/+$/, '')
  const url = raw.includes('://') ? raw : 'https://' + raw
  const parts = /^(https?):\/\/([\w.-]+)(?::(\d{1,5}))?((?:\/[\w.~-]+)*)$/i.exec(url)
  if (!parts || parts[2].split('.').some(label => !label) ||
      (parts[3] && (Number(parts[3]) === 0 || Number(parts[3]) > 65535)) ||
      parts[4].split('/').some(part => part === '.' || part === '..')) {
    throw new Error('请填写有效的服务地址')
  }
  const [, protocol, hostname, port, path] = parts
  const host = hostname.toLowerCase()
  if (protocol.toLowerCase() === 'http' && !['localhost', '127.0.0.1', '10.0.2.2'].includes(host)) {
    throw new Error('远程服务请使用 HTTPS 地址')
  }
  return protocol.toLowerCase() + '://' + host + (port ? ':' + port : '') + (path.endsWith('/api') ? path : path + '/api')
}

export function changeServer(value: string) {
  if (web) throw new Error('网页版使用当前站点的服务')
  const next = normalizeServer(value)
  if (next === selectedServer.value) return
  // Persist only explicit overrides. Reset follows the built-in default on upgrades.
  if (next === defaultServer) uni.removeStorageSync(serverKey)
  else uni.setStorageSync(serverKey, next)
  selectedServer.value = next
  if (signedIn.value) logout()
  else epoch.value++
}

// Read only the token subject and expiry for request scoping. Authorization is server-side.
function claims(token: string) {
  const encoded = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
  const bytes = new Uint8Array(uni.base64ToArrayBuffer(encoded.padEnd(Math.ceil(encoded.length / 4) * 4, '=')))
  let raw = ''
  for (const byte of bytes) raw += String.fromCharCode(byte)
  const { sub, exp } = JSON.parse(raw)
  if (!sub || !exp) throw new Error('登录凭证无效')
  return { sub: String(sub), exp: Number(exp) }
}

function save(tokens: Pair | null) {
  identity = tokens ? claims(tokens.access_token) : { sub: '', exp: 0 }
  pair = tokens
  signedIn.value = !!tokens
  // Native secrets stay in memory. The Web session belongs to this browser tab.
  // #ifdef WEB
  if (tokens) sessionStorage.setItem(key, JSON.stringify(tokens))
  else sessionStorage.removeItem(key)
  // #endif
}
export function restore() {
  if (!web) {
    try {
      const saved = uni.getStorageSync(serverKey)
      selectedServer.value = saved ? normalizeServer(String(saved)) : defaultServer
    } catch {
      selectedServer.value = defaultServer
    }
    return
  }
  // #ifdef WEB
  try { save(JSON.parse(sessionStorage.getItem(key) || 'null')) }
  catch { save(null) }
  // #endif
}
export function ownerKey() {
  return [base, identity.sub, profile.value?.tenant_id].join('|')
}
function clear() {
  epoch.value++
  refreshing = null
  profile.value = null
  save(null)
}

function check(version: number) {
  if (epoch.value !== version) throw new Error('登录状态已变化')
}

function send<T>(url: string, method: Method, body?: object, headers: Headers = {}) {
  return new Promise<T>((resolve, reject) => {
    uni.request({
      url, method, timeout: 20000,
      header: { 'Content-Type': 'application/json', ...headers },
      data: body ? JSON.stringify(body) : undefined,
      success(res) {
        let data: unknown = res.data
        if (typeof data === 'string' && data) {
          try { data = JSON.parse(data) }
          catch { return reject(errorFor(res.statusCode, null)) }
        }
        if (res.statusCode < 200 || res.statusCode >= 300) reject(errorFor(res.statusCode, data))
        else resolve((data === '' ? null : data) as T)
      },
      fail: () => reject(new Error('连接失败，请检查网络和服务地址')),
    })
  })
}

export async function login(name: string, password: string, email?: string) {
  const endpoint = server()
  const version = epoch.value
  const tokens = email === undefined
    ? await send<Pair>(endpoint + '/auth/login', 'POST', { username_or_email: name, password })
    : await send<Pair>(endpoint + '/auth/register', 'POST', { username: name, email, password })
  check(version)
  base = endpoint
  clear()
  save(tokens)
}

export function logout() {
  const refresh_token = pair?.refresh_token
  const endpoint = base
  clear()
  if (refresh_token) void send(endpoint + '/auth/logout', 'POST', { refresh_token }).catch(() => {})
  uni.reLaunch({ url: home })
}

async function rotate(version: number) {
  check(version)
  if (!pair) throw new Error('请先登录')
  if (refreshing) return refreshing
  const refresh_token = pair.refresh_token
  refreshing = send<Pair>(base + '/auth/refresh', 'POST', { refresh_token })
    .then(tokens => {
      check(version)
      if (claims(tokens.access_token).sub !== identity.sub) throw new ApiError(401, '账号已变化')
      save(tokens)
    }).catch(err => {
      if (version === epoch.value && [401, 403].includes(err.status)) {
        clear()
        uni.reLaunch({ url: home })
        throw new Error('登录已过期，请重新登录')
      }
      throw err
    }).finally(() => { if (version === epoch.value) refreshing = null })
  return refreshing
}

// A token may rotate while other requests are in flight. Only reads are safe to repeat.
export async function authorized<T>(path: string, read: boolean, run: (url: string, headers: Headers) => Promise<T>) {
  const version = epoch.value
  if (!pair) throw new Error('请先登录')
  if (identity.exp * 1000 < Date.now() + 60000) await rotate(version)
  for (let attempt = 0; ; attempt++) {
    check(version)
    const token = pair.access_token
    const headers: Headers = { Authorization: 'Bearer ' + token, 'X-Expected-User-ID': identity.sub }
    if (profile.value) headers['X-Expected-Tenant-ID'] = profile.value.tenant_id
    try {
      const result = await run(base + path, headers)
      check(version)
      return result
    } catch (err) {
      check(version)
      if (!(err instanceof ApiError)) throw err
      if (err.status === 409 && err.message.includes('租户已切换')) {
        epoch.value++
        profile.value = null
        refreshing = null
        uni.reLaunch({ url: home })
      }
      if (err.status !== 401 || attempt > 0) throw err
      if (pair.access_token === token) await rotate(version)
      if (!read) throw new ApiError(401, '登录已刷新，请重新提交')
    }
  }
}

export function api<T>(path: string, method: Method = 'GET', body?: object) {
  return authorized(path, method === 'GET', (url, headers) => send<T>(url, method, body, headers))
}

export async function loadProfile() {
  const version = epoch.value
  const data = await api<Profile>('/settings/profile')
  check(version)
  profile.value = data
}

export async function switchTenant(id: string) {
  const version = epoch.value
  const data = await api<Profile>('/settings/active-tenant', 'PUT', { tenant_id: id })
  check(version)
  epoch.value++
  refreshing = null
  profile.value = data
  uni.reLaunch({ url: home })
}

export function uploadPhoto(path: string, sessionId: string) {
  return authorized('/chat/attachments', false, (url, header) => new Promise<Photo>((resolve, reject) => {
    uni.uploadFile({
      url, header, name: 'file', filePath: path, formData: sessionId ? { session_id: sessionId } : {},
      success(res) {
        try {
          const data = JSON.parse(res.data)
          if (res.statusCode >= 200 && res.statusCode < 300) resolve(data)
          else reject(errorFor(res.statusCode, data))
        } catch { reject(new Error('图片上传失败')) }
      },
      fail: () => reject(new Error('图片上传失败，请检查网络')),
    })
  }))
}
