import { ref, shallowRef, watch } from 'vue'
import { ApiError, errorMessage, request } from './api'
import type { Page } from './business'

export function useListing<T, Extra = unknown>(endpoint: () => string, unauthorized: () => void, size = 10, message = errorMessage) {
  const page = ref(1)
  const data = shallowRef<Page<T> & Extra>()
  const loading = ref(false)
  const failure = ref('')
  const retry = ref(0)
  watch(endpoint, () => { page.value = 1 })
  watch([endpoint, page, retry], async ([path, current], _, cleanup) => {
    if (!path) return
    const controller = new AbortController()
    cleanup(() => controller.abort())
    data.value = undefined
    loading.value = true
    failure.value = ''
    try {
      const result = await request<Page<T> & Extra>(path + '&page=' + current + '&size=' + size,
        undefined, undefined, controller.signal)
      if (controller.signal.aborted) return
      if (current > 1 && !result.items.length) page.value = 1
      else data.value = result
    } catch (error) {
      if (controller.signal.aborted) return
      failure.value = message(error)
      if (error instanceof ApiError && [401, 403].includes(error.status)) unauthorized()
    } finally {
      if (!controller.signal.aborted) loading.value = false
    }
  }, { immediate: true })
  return { page, data, loading, failure, size, retry }
}
