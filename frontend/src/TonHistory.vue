<script setup lang="ts">
import { ref, watch } from 'vue'
import { request } from './api'
import { stamp } from './business'
import { roleNames } from './model'
import { changes, denied, failureText, type Terms } from './ton'

interface Entry {
  revision: string
  at: string
  role: 'owner' | 'manager'
  by_self: boolean
  reason: string
  previous: Terms
  current: Terms
}
const emit = defineEmits<{ unauthorized: [] }>()
const page = ref(1), retry = ref(0), error = ref('')
const data = ref<{ items: Entry[]; more: boolean }>()
watch([page, retry], async (_, __, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  data.value = undefined
  error.value = ''
  try {
    const response = await request<{ items: Entry[]; more: boolean }>('ton/history?page=' + page.value,
      undefined, undefined, controller.signal)
    if (!controller.signal.aborted) data.value = response
  } catch (e) {
    if (controller.signal.aborted) return
    error.value = failureText(e)
    if (denied(e)) emit('unauthorized')
  }
}, { immediate: true })
</script>

<template>
  <section class="panel">
    <h2>سابقه تغییرات TON</h2>
    <p class="hint">ساعت‌ها به وقت تهرانه. روی هر تغییر بزنین تا جزئیاتش رو ببینین.</p>
    <p v-if="error" class="warning mt-3" role="alert">{{ error }} <button @click="retry++">تلاش دوباره</button></p>
    <p v-else-if="!data" role="status">داریم سابقه رو می‌گیریم…</p>
    <template v-else>
      <p v-if="!data.items.length" class="mt-3">هنوز تغییری ثبت نشده.</p>
      <details v-for="item in data.items" :key="item.revision" class="py-4 border-b border-line">
        <summary class="cursor-pointer">نسخه {{ item.revision }} · {{ stamp(item.at) }} · {{ roleNames[item.role] }} {{ item.by_self ? '(شما)' : '' }}</summary>
        <p class="my-3">دلیل تغییر · {{ item.reason }}</p>
        <div class="rounded-xl bg-pale px-4">
          <div v-for="change in changes(item.previous, item.current)" :key="change.label" class="detail flex-wrap">
            <span>{{ change.label }}</span>
            <div><bdi>{{ change.before }}</bdi> ← <bdi class="font-bold">{{ change.after }}</bdi></div>
          </div>
        </div>
      </details>
      <div v-if="page > 1 || data.more" class="actions">
        <button class="btn white" :disabled="page === 1" @click="page--">قبلی</button>
        <button class="btn white" :disabled="!data.more" @click="page++">بعدی</button>
      </div>
    </template>
  </section>
</template>
