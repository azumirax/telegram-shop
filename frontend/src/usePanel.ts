import { salesLink } from './sales'
import { serviceLink } from './services'
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { api, ApiError, errorMessage } from './api'
import { availableSections, type Change, type Section, type Session } from './model'

export function usePanel() {
  const state = shallowRef<Session>()
  const allowed = computed(() => state.value ? availableSections(state.value) : [])
  const section = ref<Section>()
  const pending = ref(false)
  const checking = ref(true)
  const unavailable = ref(false)
  const notice = ref('')
  const saved = ref(false)
  const expired = ref(false)

  function reset() {
    section.value = undefined
    state.value = undefined
    notice.value = ''
    saved.value = false
    unavailable.value = false
  }

  function enter(next: Session, destination?: Section) {
    const ton = !state.value && location.hash === '#ton' && next.role === 'owner'
    const service = !state.value && next.role === 'owner' && next.services_trial ? serviceLink(location.hash) : undefined
    const sales = !state.value && next.role === 'owner' && next.services_trial && (location.hash === '#passkey' || salesLink(location.hash))
    state.value = next
    section.value = destination ?? (sales ? 'sales' : service?.section) ?? (ton ? 'finance' : allowed.value[0])
    expired.value = false
    unavailable.value = false
  }

  async function refresh(destination?: Section, message = '') {
    if (pending.value) return
    pending.value = true
    try {
      const next = await api.session()
      const previous = state.value
      const changed = previous && next.revision !== previous.revision
      const switched = previous && previous.csrf !== next.csrf
      saved.value = false
      notice.value = message || (changed && destination === section.value
        ? 'اطلاعات تغییر کرده است. نسخه جدید را بررسی کنید.' : '')
      enter(next, switched ? undefined : destination)
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        expired.value = !!state.value
        reset()
      } else {
        unavailable.value = true
        notice.value = errorMessage(error)
      }
    } finally {
      checking.value = false
      pending.value = false
    }
  }

  async function logout() {
    if (pending.value || !state.value) return
    pending.value = true
    try {
      await api.logout(state.value.csrf)
      reset()
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        reset()
      } else {
        pending.value = false
        await refresh(section.value, 'خروج تأیید نشد. دوباره گزینه خروج را بزنید.')
      }
    } finally {
      pending.value = false
    }
  }

  async function save(change: Change) {
    if (!state.value || pending.value) return
    pending.value = true
    notice.value = ''
    saved.value = false
    try {
      enter(await api.save(state.value, change), section.value)
      saved.value = true
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        expired.value = true
        reset()
      } else if (error instanceof ApiError && [422, 429].includes(error.status)) {
        notice.value = errorMessage(error)
      } else {
        const message = error instanceof ApiError && [403, 409].includes(error.status)
          ? errorMessage(error)
          : 'نتیجه ذخیره مشخص نیست. پیش از تلاش دوباره، مقدار فعلی را بررسی کنید.'
        pending.value = false
        await refresh(section.value, message)
      }
    } finally {
      pending.value = false
    }
  }

  function resume() {
    if (state.value && !document.hidden) void refresh(section.value)
  }
  onMounted(() => {
    void refresh()
    document.addEventListener('visibilitychange', resume)
  })
  onUnmounted(() => document.removeEventListener('visibilitychange', resume))

  return { state, allowed, section, pending, checking, unavailable, notice, saved, expired,
    refresh, enter, save, logout }
}
