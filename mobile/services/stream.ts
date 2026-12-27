import { eventDecoder, type StreamEvent } from '../domain/sse.ts'
import { authorized, epoch, errorFor } from './http.ts'

// Closing the subscription never cancels the server run. Stop uses a separate POST.
export function subscribe(path: string, body: object | null, receive: (event: StreamEvent) => void) {
  let closed = false
  let abort = () => {}
  const version = epoch.value
  const active = () => !closed && epoch.value === version
  const result = authorized(path, false, async (url, header) => {
    if (!active()) return
    const decoder = eventDecoder(event => { if (active()) receive(event) })
    const method = body ? 'POST' : 'GET'
    const data = body ? JSON.stringify(body) : undefined
    header.Accept = 'text/event-stream'
    if (body) header['Content-Type'] = 'application/json'
    // #ifdef WEB
    const controller = new AbortController()
    abort = () => controller.abort()
    const response = await fetch(url, { method, headers: header, body: data, signal: controller.signal })
    if (!response.ok) throw errorFor(response.status, await response.json().catch(() => null))
    const reader = response.body?.getReader()
    if (!reader) throw new Error('未收到事件流')
    try {
      while (active()) {
        const part = await reader.read()
        if (part.done) break
        decoder.push(part.value)
      }
    } finally { await reader.cancel().catch(() => {}) }
    // #endif
    // #ifdef APP
    await new Promise<void>((resolve, reject) => {
      let status = 0
      let chunks = false
      const task = uni.request({
        url, header, method, data, enableChunked: true, dataType: 'text', timeout: 600000,
        success(res) {
          status = res.statusCode
          if (status < 200 || status >= 300) {
            let error: unknown = res.data
            try { if (typeof error === 'string') error = JSON.parse(error) } catch { error = null }
            return reject(errorFor(status, error))
          }
          if (!chunks && active()) return reject(new Error('未收到分块数据'))
          resolve()
        },
        fail: () => reject(new Error('连接已断开')),
      })
      abort = () => task.abort()
      task.onHeadersReceived(res => { status = res.statusCode })
      task.onChunkReceived(chunk => {
        if (!active() || status >= 400) return
        chunks = true
        try { decoder.push(new Uint8Array(chunk.data)) }
        catch (err) { reject(err); task.abort() }
      })
    })
    // #endif
    if (active()) decoder.finish()
  })
  return { result, close() { closed = true; abort() } }
}
