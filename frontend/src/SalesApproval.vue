<script setup lang="ts">
import { request } from './api'
import { number } from './services'
import OwnerProof from './OwnerProof.vue'
import { actions, type Change, type ReviewRow, type SalesReport } from './sales'

const props = defineProps<{ csrf: string; change: Change; rows: ReviewRow[] }>()
const emit = defineEmits<{ saved: [SalesReport]; cancel: []; reload: []; unauthorized: [] }>()
const pending = defineModel<boolean>('pending', { required: true })
async function submit(body: object, signal: AbortSignal) {
  pending.value = true
  try {
    const result = await request<SalesReport>('sales/change', body, props.csrf, signal)
    if (!signal.aborted) emit('saved', result)
  } finally {
    if (!signal.aborted) pending.value = false
  }
}
</script>
<template>
  <section class="panel">
    <div class="split flex-wrap">
      <h2>{{ actions[change.action] }}</h2><span class="pill neutral">نسخه {{ number(change.revision) }}</span>
    </div>
    <p class="mt-1">مقدار قبلی و جدید رو بررسی کنین.</p>
    <div class="mt-4 px-3 rounded-xl bg-pale">
      <div v-for="row in rows" :key="row.label" class="detail flex-wrap">
        <span>{{ row.label }}</span><div><bdi>{{ row.before }}</bdi> ← <bdi class="font-bold">{{ row.after }}</bdi></div>
      </div>
    </div>
    <OwnerProof :intent="{ csrf, path: 'sales', body: change, submit }" ask-reason label="ادامه برای تایید" :pending="pending"
      @cancel="emit('cancel')" @reload="emit('reload')" @unauthorized="emit('unauthorized')" />
  </section>
</template>
