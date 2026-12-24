<script setup lang="ts">
import { computed, onUnmounted, ref, shallowRef, watch } from 'vue'
import { ChevronLeft, CircleCheck, Clock3, FileClock, FileText, History, LockKeyhole, RefreshCw } from '@lucide/vue'
import { latin, stamp } from './business'
import { digits } from './model'
import { evidence, events, states, validCaseQuery, type IdentityCase, type QueueSummary } from './identity'
import { useListing } from './useListing'
import Pager from './Pager.vue'
import IdentityReview from './IdentityReview.vue'

const props = defineProps<{ csrf: string; initial: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const query = ref(props.initial), filter = ref(props.initial), state = ref('')
const review = shallowRef<IdentityCase>(), past = shallowRef<IdentityCase>()
const history = ref<HTMLDialogElement>()
const success = ref(false)
const valid = computed(() => validCaseQuery(query.value))
const { page, data, loading, failure, size, retry } = useListing<IdentityCase, QueueSummary>(
  () => 'identity?' + new URLSearchParams({ q: filter.value, state: state.value }),
  () => emit('unauthorized'))
let timer: number | undefined
watch(query, v => {
  clearTimeout(timer)
  if (valid.value) timer = window.setTimeout(() => { filter.value = latin(v).toUpperCase() }, 300)
})
onUnmounted(() => clearTimeout(timer))
function open(item: IdentityCase) {
  success.value = false
  if (item.state === 'pending') {
    review.value = item
    window.scrollTo(0, 0)
  } else {
    past.value = item
    history.value?.showModal()
  }
}
function close(saved = false) {
  success.value = saved
  review.value = undefined
  retry.value++
  window.scrollTo(0, 0)
}
</script>

<template>
  <IdentityReview v-if="review && data" :key="review.id" :item="review" :csrf="csrf" :summary="data"
    v-model:pending="pending" @close="close" @unauthorized="emit('unauthorized')" />
  <template v-else>
    <header class="lead">
      <div><h1>احراز کامل</h1><p>تایید سطح فقط پس از بررسی مدارک انجام می‌شود.</p></div>
    </header>
    <slot />
    <div v-if="success" role="status" class="success mb-4"><CircleCheck />نتیجه بررسی ثبت شد.</div>
    <div v-if="data" class="stats">
      <div class="panel"><div class="icon peach"><Clock3 /></div><div><small>در انتظار بررسی</small>
        <strong>{{ digits(data.summary.pending) }}</strong></div></div>
      <div class="panel"><div class="icon"><FileClock /></div><div><small>نیاز به اصلاح</small>
        <strong>{{ digits(data.summary.correction) }}</strong></div></div>
      <div class="panel"><div class="icon"><CircleCheck /></div><div><small>تایید شده</small>
        <strong>{{ digits(data.summary.approved) }}</strong></div></div>
    </div>
    <section class="panel">
      <div class="split border-b border-line pb-4 flex-wrap">
        <h2>صف بررسی</h2><span class="pill neutral"><LockKeyhole />فقط افراد مجاز</span>
      </div>
      <div class="grid sm:grid-cols-2 gap-3 my-4">
        <label>جستجو<input v-model="query" type="search" class="field" placeholder="شناسه کاربر یا پرونده"
          :aria-invalid="!valid" maxlength="24" /></label>
        <label>وضعیت<select v-model="state" class="field">
          <option value="">همه وضعیت‌ها</option>
          <option v-for="(label, key) in states" :key="key" :value="key">{{ label }}</option>
        </select></label>
      </div>
      <p v-if="!valid" role="alert" class="invalid">شناسه عددی کاربر یا شناسه پرونده مانند <bdi>K-123</bdi> وارد کنید.</p>
      <p v-else-if="loading || latin(query).toUpperCase() !== filter" role="status">دریافت پرونده‌ها…</p>
      <div v-else-if="failure">
        <p role="alert" class="warning">{{ failure }}</p>
        <button class="btn white mt-3" @click="retry++"><RefreshCw />تلاش دوباره</button>
      </div>
      <template v-else-if="data?.items.length">
        <article v-for="item in data.items" :key="item.id" class="case-row">
          <div class="flex items-center gap-3">
            <span class="icon"><FileText /></span>
            <div><bdi class="font-bold">K-{{ item.id }}</bdi>
              <small class="block text-muted">کاربر {{ digits(item.user_id) }} · {{ stamp(item.submitted_at) }}</small>
            </div>
          </div>
          <span class="pill" :class="{ waiting: item.state === 'pending', neutral: !['pending','approved'].includes(item.state) }">
            {{ states[item.state] }}
          </span>
          <button v-if="item.state === 'pending'" class="btn" @click="open(item)">بررسی<ChevronLeft /></button>
          <button v-else class="btn white" @click="open(item)"><History />سابقه</button>
        </article>
        <Pager v-model="page" :total="data.total" :size="size" />
      </template>
      <p v-else>پرونده‌ای پیدا نشد.</p>
    </section>
    <dialog ref="history" class="panel" aria-label="سابقه بررسی" @close="past = undefined">
      <template v-if="past">
        <h2>سابقه بررسی <bdi>K-{{ past.id }}</bdi></h2>
        <div class="detail"><span>نتیجه</span><b>{{ states[past.state] }}</b></div>
        <div v-if="past.correction" class="detail"><span>بخش نیازمند اصلاح</span><b>{{ evidence[past.correction] }}</b></div>
        <div v-if="past.reason" class="detail"><span>دلیل</span><b>{{ past.reason }}</b></div>
        <div v-for="(event, i) in past.events" :key="i" class="py-3 border-t border-line">
          <b>{{ events[event.event] }} {{ event.kind ? ' · ' + evidence[event.kind] : '' }}</b>
          <small class="block text-muted">{{ stamp(event.at) }} · {{ event.actor_id ? 'شناسه ' + digits(event.actor_id) : 'سامانه' }}</small>
          <p v-if="event.reason" class="text-sm">{{ event.reason }}</p>
        </div>
        <button class="btn mt-3 w-full" @click="history?.close()">بازگشت</button>
      </template>
    </dialog>
  </template>
</template>

<style scoped>
.case-row { display: grid; align-items: center; grid-template-columns: minmax(0,1.3fr) 1fr 110px; gap: 12px;
  padding: 18px 0; border-bottom: 1px solid var(--color-line); }
.case-row .pill { justify-self: center; }
.waiting { background: #ffefd7; color: #874914; }
@media(max-width: 700px) {
  .case-row { grid-template-columns: minmax(0,1fr) auto; gap: 6px; }
  .case-row > div { grid-column: span 2; }
  .case-row .pill { justify-self: start; }
}
</style>
