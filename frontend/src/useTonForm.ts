import { onMounted, onScopeDispose, ref, shallowRef, useTemplateRef, type Ref } from 'vue'
import { ApiError, request } from './api'
import { validReason } from './model'
import { denied, failureText } from './ton'
import type Confirmation from './Confirmation.vue'

// Never auto-repeat a write. A lost response requires the owner to read the records again.
export function useTonForm<Result, Change extends { reason: string }>(
  endpoint: 'risk' | 'supply' | 'review', props: { csrf: string }, pending: Ref<boolean>,
  unauthorized: () => void, reset: (data: Result) => void, query = '',
) {
  const data = shallowRef<Result>(), reviewed = shallowRef<Change>()
  const modal = useTemplateRef<InstanceType<typeof Confirmation>>('modal')
  const error = ref(''), stale = ref(false), success = ref(false)
  const controller = new AbortController()
  const path = 'ton/' + endpoint
  function clear() {
    if (!stale.value) error.value = ''
    success.value = false
  }
  function cancel() {
    clear()
    reviewed.value = undefined
    if (data.value) reset(data.value)
  }
  async function load() {
    if (pending.value) return
    data.value = undefined
    stale.value = false
    clear()
    try {
      data.value = await request<Result>(path + query, undefined, undefined, controller.signal)
      cancel()
    } catch (e) {
      if (controller.signal.aborted) return
      error.value = e instanceof ApiError && e.status === 403
        ? 'این بخش فقط برای مالک آزمایشی فعاله. حسابتون رو بررسی کنین.' : failureText(e)
      if (denied(e)) unauthorized()
    }
  }
  function review(change: Change) {
    if (!data.value || stale.value || pending.value) return
    clear()
    if (!validReason(change.reason)) {
      error.value = 'دلیل رو توی یک خط، بین ۱ تا ۱۶۰ حرف بنویسین.'
      return
    }
    reviewed.value = change
    modal.value?.show()
  }
  async function save(authorized?: object) {
    if (!authorized && endpoint !== 'review') return
    if (!data.value || !reviewed.value || stale.value || pending.value) return
    pending.value = true
    clear()
    try {
      data.value = await request<Result>(path, authorized ?? { ...reviewed.value, confirmed: true }, props.csrf)
      cancel()
      success.value = true
    } catch (e) {
      stale.value = !(e instanceof ApiError) || ![401, 403, 422].includes(e.status)
      if (e instanceof ApiError && e.status === 409) {
        error.value = endpoint === 'supply' ? 'ثبت سند انجام نشد. شناسه تکراری یا رزرو باز رو بررسی کنین.'
          : 'نسخه تغییر کرده. آخرین وضعیت رو بگیرین و دوباره بررسی کنین.'
      } else if (stale.value) {
        error.value = 'نتیجه ثبت مشخص نیست. قبل از هر کاری، آخرین وضعیت رو بررسی کنین.'
      } else {
        error.value = failureText(e)
      }
      if (denied(e)) {
        pending.value = false
        unauthorized()
      }
    } finally {
      pending.value = false
    }
  }
  onMounted(load)
  onScopeDispose(() => controller.abort())
  return { data, reviewed, error, stale, success, clear, cancel, load, review, save }
}
