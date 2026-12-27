import { ref, watch } from 'vue'
import { home, message, web } from '../services/http.ts'

export const dark = ref(false)
export const foreground = ref(true)
export function initTheme() {
  dark.value = uni.getStorageSync('agent-platform.mobile.theme') === 'dark'
  watch(dark, value => {
    uni.setStorageSync('agent-platform.mobile.theme', value ? 'dark' : 'light')
    // #ifdef APP
    uni.setAppTheme({ theme: value ? 'dark' : 'light' })
    uni.setNavigationBarColor({ frontColor: value ? '#ffffff' : '#000000', backgroundColor: value ? '#15171e' : '#f6f7fb' })
    // #endif
  }, { immediate: true })
}
export function attrs(label: string) {
  return web ? { 'aria-label': label, role: 'button', tabindex: '0' } : {}
}
export function notice(value: unknown) {
  uni.showToast({ title: typeof value === 'string' ? value : message(value), icon: 'none', duration: 2200 })
}
export function confirm(title: string, content: string, confirmText = '确定') {
  return new Promise<boolean>(resolve => uni.showModal({
    title, content, confirmText, cancelText: '取消',
    success: r => resolve(r.confirm), fail: () => resolve(false),
  }))
}
export function back() {
  if (getCurrentPages().length > 1) uni.navigateBack({ animationDuration: 150 })
  else uni.reLaunch({ url: home })
}
let opening = false
export function chat(agentId: string, sessionId = '', roomId = '') {
  if (opening) return
  opening = true
  uni.navigateTo({
    url: '/pages/chat/index?agent=' + encodeURIComponent(agentId)
      + '&session=' + encodeURIComponent(sessionId) + '&room=' + encodeURIComponent(roomId),
    animationDuration: 150,
    fail: () => notice('无法打开对话，请重试'),
    complete: () => { opening = false },
  })
}
export function copy(value: string) {
  uni.setClipboardData({ data: value, fail: () => notice('复制失败') })
}
export function dateText(raw?: string | null) {
  if (!raw) return '暂无'
  const date = new Date(raw)
  const pad = (n: number) => String(n).padStart(2, '0')
  const today = new Date()
  const year = today.getFullYear() === date.getFullYear() ? '' : date.getFullYear() + '/'
  const day = today.toDateString() === date.toDateString() ? '' : year + pad(date.getMonth() + 1) + '/' + pad(date.getDate()) + ' '
  return day + pad(date.getHours()) + ':' + pad(date.getMinutes())
}
export const statusText: Record<string, string> = {
  queued: '等待中', running: '运行中', waiting_user: '等待确认', stopping: '停止中',
  stopped: '已停止', cancelled: '已取消', completed: '已完成', failed: '失败',
  partial: '部分完成', interrupted: '已中断', success: '成功', error: '错误', timeout: '超时',
  browser_handoff: '请在 Web 端接管浏览器', passed: '验证通过', unverified: '未验证',
}
