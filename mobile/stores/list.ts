import { onUnmounted, ref, shallowRef, watch } from 'vue'
import { ApiError, epoch, message } from '../services/http.ts'

type FetchPage<T> = (offset: number) => Promise<{ items: T[]; total?: number }>
export const listFreshMs = 30_000

// The list belongs to this component, query and login. Switching tabs keeps the
// view mounted. Only a refresh of the same query may leave its rows on screen.
export function useList<T>(fetchPage: FetchPage<T>, limit = 30, query = () => '') {
  const items = shallowRef<T[]>([])
  const error = ref(''), loading = ref(true), more = ref(false), paging = ref(false), refreshing = ref(false)
  let serial = 0, loadedAt = 0
  let loadedKey: string | undefined, pendingKey: string | undefined

  function clear() {
    serial++
    pendingKey = loadedKey = undefined
    items.value = []
    error.value = ''
    loading.value = true
    paging.value = refreshing.value = more.value = false
  }
  watch(epoch, clear, { flush: 'sync' })
  onUnmounted(() => { serial++ })

  async function load(append = false, force = false) {
    const key = query()
    if (!force && pendingKey === key) return
    if (append && (!more.value || pendingKey !== undefined || key !== loadedKey)) return
    const request = ++serial
    const scope = epoch.value
    const current = () => request === serial && scope === epoch.value && key === query()
    const offset = append ? items.value.length : 0
    pendingKey = key
    if (loadedKey !== key) {
      loadedKey = undefined
      items.value = []
      more.value = false
    }
    error.value = ''
    loading.value = !append && items.value.length === 0
    refreshing.value = !append && !loading.value
    paging.value = append
    try {
      const page = await fetchPage(offset)
      if (!current()) return
      items.value = append ? items.value.concat(page.items) : page.items
      more.value = page.total === undefined ? page.items.length === limit : items.value.length < page.total
      loadedKey = key
      loadedAt = Date.now()
    } catch (err) {
      if (!current()) return
      error.value = message(err)
      loadedAt = 0
      if (err instanceof ApiError && [401, 403, 404, 409].includes(err.status)) {
        loadedKey = undefined
        items.value = []
        more.value = false
      }
    } finally {
      if (request === serial) {
        pendingKey = undefined
        loading.value = paging.value = refreshing.value = false
      }
    }
  }

  function refreshIfStale() {
    if (loadedKey !== query() || Date.now() - loadedAt >= listFreshMs) return load()
  }
  return { items, error, loading, load, more, paging, refreshing, refreshIfStale }
}

// Explicit refreshes and changes made in chat take priority over freshness.
// A hidden tab waits for its next activation before accessing the API.
export function useTabList<T>(props: { active: boolean; revision: number }, fetchPage: FetchPage<T>, query?: () => string) {
  const list = useList(fetchPage, 30, query)
  let seen: number | undefined
  watch([() => props.active, () => props.revision], ([active, revision]) => {
    if (!active) return
    if (seen === revision) void list.refreshIfStale()
    else void list.load(false, true)
    seen = revision
  }, { immediate: true })
  return list
}
