<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RefreshCw, Search } from '@lucide/vue'
import { request } from './api'
import { latin, stamp, validQuery } from './business'
import { denied, failureText, toman } from './ton'
import { number, providers, services, stages, type Report, type Service, type Stage } from './services'

const props = defineProps<{ service: Service }>()
const emit = defineEmits<{ unauthorized: [] }>()
const [name, unit] = services[props.service]
const data = ref<Report>(), error = ref(''), retry = ref(0)
const query = ref(''), filter = ref(''), detail = ref(''), state = ref<Stage | ''>('')
const cursors = ref<string[]>([]), errors = ref(false)
const valid = computed(() => !query.value.trim() || (query.value.includes('-') && validQuery(query.value)))
const row = computed(() => detail.value && data.value?.items.find(item => item.id === detail.value))
const totals = computed(() => {
  const items = data.value?.items ?? []
  let held = 0n, profit = 0n
  for (const item of items) {
    if (item.state === 'reserved' || item.state === 'unknown') held += BigInt(item.total)
    if (item.state === 'delivered' && item.profit != null) profit += BigInt(item.profit)
  }
  return { count: items.length.toLocaleString('fa-IR'), held: toman(String(held)), profit: toman(String(profit)) }
})
function select(issues: boolean) {
  errors.value = issues
  state.value = issues ? 'unknown' : ''
  query.value = filter.value = detail.value = ''
  cursors.value = []
}
function search() {
  if (!valid.value) return
  cursors.value = []
  filter.value = latin(query.value)
  retry.value++
}
function reason(stage: Stage, code: string) {
  if (code === 'preflight_failed') return 'بررسی قیمت، هزینه یا مسیر قبل از ارسال موفق نبود.'
  if (code === 'rejected') return 'عدم تحویل تایید شد و اعتبار آزاد شد.'
  if (stage === 'unknown') return 'درخواست تحویل ثبت شد. تا نتیجه قطعی، اعتبار در رزرو می‌مونه.'
  if (stage === 'reserved') return 'اعتبار و موجودی رزرو شدن.'
  if (stage === 'delivered') return 'تحویل تایید شد و یک برداشت ثبت شد.'
  return stages[stage]
}
const path = computed(() => {
  const params = new URLSearchParams()
  if (detail.value) params.set('q', detail.value)
  else {
    if (state.value) params.set('state', state.value)
    if (filter.value) params.set('q', filter.value)
    const before = cursors.value.at(-1)
    if (before) params.set('before', before)
  }
  return 'services/' + props.service + '/orders?' + params
})
watch([path, retry], async (_, __, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  error.value = ''
  data.value = undefined
  try {
    const result = await request<Report>(path.value, undefined, undefined, controller.signal)
    if (!controller.signal.aborted) data.value = result
  } catch (e) {
    if (controller.signal.aborted) return
    error.value = failureText(e)
    if (denied(e)) emit('unauthorized')
  }
}, { immediate: true })
</script>

<template>
  <div class="flex flex-wrap gap-2 mb-4">
    <button class="btn" :class="{white: errors}" @click="select(false)">سفارش‌ها</button>
    <button class="btn" :class="{white: !errors}" @click="select(true)">خطاها و عملیات ناموفق</button>
  </div>
  <div v-if="data && !detail" class="stats">
    <div class="panel"><div><small>سفارش‌های این صفحه</small><strong>{{ totals.count }}</strong></div></div>
    <div class="panel"><div><small>اعتبار رزرو شده این صفحه</small><strong>{{ totals.held }}</strong></div></div>
    <div class="panel"><div><small>سود تحویل‌های این صفحه</small><strong>{{ totals.profit }}</strong></div></div>
  </div>
  <section class="panel">
    <div class="split flex-wrap">
      <h2>{{ detail ? 'جزئیات سفارش' : errors ? 'پیگیری خطاهای' : 'سفارش‌های' }} {{ name }}</h2>
      <button v-if="detail" class="btn white" @click="detail = ''">برگشت به سفارش‌ها</button>
      <a v-else :href="'/admin/#services/' + service" target="_blank" rel="noopener" class="text-brand underline">تنظیمات {{ name }}</a>
    </div>
    <template v-if="!detail">
      <p class="hint mt-2">زمان‌ها به وقت تهرانه. برای بررسی هر سفارش، جزئیاتش رو باز کنین.</p>
      <div class="split flex-wrap mt-4">
        <form class="flex gap-2 grow max-w-md" @submit.prevent="search">
          <input type="search" class="field" v-model="query" autocomplete="off" maxlength="36" :aria-invalid="!valid"
            aria-label="کد پیگیری" placeholder="کد کامل سفارش" dir="ltr">
          <button class="btn white px-3" aria-label="جستجو" :disabled="!valid"><Search /></button>
        </form>
        <div class="flex gap-2">
          <select class="field" aria-label="وضعیت سفارش" v-model="state" @change="cursors = []">
            <option v-if="!errors" value="">همه وضعیت‌ها</option>
            <template v-for="(label, id) in stages" :key="id">
              <option v-if="!errors || id === 'unknown' || id === 'failed'" :value="id">{{ label }}</option>
            </template>
          </select>
          <button class="btn white px-3" aria-label="دریافت دوباره" :disabled="!data && !error" @click="retry++"><RefreshCw /></button>
        </div>
      </div>
      <p v-if="!valid" class="invalid mt-2">کد سفارش رو کامل و با خط تیره وارد کنین.</p>
      <p v-if="filter" class="mt-2">نتیجه برای <bdi>{{ filter }}</bdi>
        <button class="text-brand underline" @click="query = ''; search()">حذف جستجو</button></p>
    </template>
    <p v-if="error" role="alert" class="warning mt-4">{{ error }}
      <button class="underline" @click="retry++">تلاش دوباره</button></p>
    <p v-else-if="!data" role="status" class="mt-4">داریم سفارش‌ها رو می‌گیریم…</p>
    <template v-else-if="row">
      <div class="detail flex-wrap"><span>کد پیگیری</span><bdi class="select-all">{{ row.id }}</bdi></div>
      <div class="detail"><span>وضعیت</span><b>{{ stages[row.state] }}</b></div>
      <div class="detail"><span>مقدار</span>{{ number(row.units) }} {{ unit }}</div>
      <div class="detail flex-wrap"><span>مسیر اولیه</span>{{ providers[row.provider] }} · نسخه {{ number(row.revision) }}</div>
      <div class="detail"><span>مبلغ سفارش</span><bdi>{{ toman(row.total) }}</bdi></div>
      <div class="detail"><span>اعتبار</span>{{ row.state === 'delivered' ? 'برداشت شد' :
        row.state === 'reserved' || row.state === 'unknown' ? 'رزرو شده' : row.state === 'failed' ? 'آزاد شد' : 'برداشت نشده' }}</div>
      <template v-if="row.state === 'delivered'">
        <div class="detail"><span>هزینه تامین</span><bdi>{{ toman(row.cost) }}</bdi></div>
        <div class="detail"><span>کارمزد</span><bdi>{{ toman(row.fee) }}</bdi></div>
        <div class="detail"><span>سود خالص</span><bdi>{{ toman(row.profit) }}</bdi></div>
        <div v-if="row.receipt" class="detail flex-wrap"><span>مرجع تحویل</span><bdi dir="ltr" class="select-all">{{ row.receipt }}</bdi></div>
      </template>
      <p v-if="row.state === 'unknown'" class="warning mt-3">تا نتیجه قطعی، دوباره سفارش ندین و اعتبار رو برنگردونین. فقط وضعیت همین سفارش رو بررسی کنین.</p>
      <h3 class="mt-5">سابقه سفارش به وقت تهران</h3>
      <ol class="border-r-2 border-line pr-4 mt-3">
        <li v-for="item in row.events" :key="item.state" class="mb-3">
          <small class="block text-muted">{{ stamp(item.at) }}</small>{{ reason(item.state, item.reason) }}
        </li>
      </ol>
      <template v-if="row.state === 'unknown' || row.state === 'reserved'">
        <button class="btn mt-4" @click="retry++">بررسی وضعیت همین سفارش</button>
        <p class="hint mt-2">آخرین نتیجه ثبت‌شده رو می‌خونیم. سفارش دوباره ارسال نمی‌شه.</p>
      </template>
    </template>
    <template v-else>
      <p v-if="!data.items.length || detail" class="mt-5">سفارشی با این مشخصات پیدا نشد.</p>
      <template v-else>
        <div class="order headings"><span>کد سفارش</span><span>زمان تهران</span><span>مبلغ</span><span>وضعیت</span></div>
        <article v-for="item in data.items" :key="item.id" class="order">
          <bdi class="select-all">{{ item.id }}</bdi>
          <span class="hint">{{ stamp(item.at) }}</span>
          <bdi>{{ toman(item.total) }}</bdi>
          <span class="pill" :class="item.state">{{ stages[item.state] }}</span>
          <button class="btn white" @click="detail = item.id">جزئیات</button>
          <p v-if="errors" class="col-span-full text-sm">{{ reason(item.state, item.reason) }}</p>
        </article>
      </template>
      <div class="actions" v-if="cursors.length || data.more">
        <button class="btn white" :disabled="!cursors.length" @click="cursors.pop()">قبلی</button>
        <button class="btn white" :disabled="!data.more" @click="cursors.push(data.items[data.items.length-1].id)">بعدی</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.order { display:grid; align-items:center; grid-template-columns: minmax(0,1.6fr) 1fr 1fr 1fr 90px;
  gap:12px; padding:14px 8px; font-size:14px; border-bottom:1px solid var(--color-line); }
.order > * { min-width:0 }
.order .pill { justify-self:start; background:#eff3f1; color:var(--color-muted) }
.order .unknown, .order .reserved { background:#ffefd7; color:#874914 }
.order .delivered { background:var(--color-mint); color:var(--color-brand) }
.order .failed { background:#ffebe7; color:#a63427 }
.headings { margin-top:18px; font-size:13px; color:var(--color-muted); background:#f5f8f6; border-radius:9px }
@media(max-width:850px), (min-width:971px) and (max-width:1130px) {
  .order { grid-template-columns:repeat(2,minmax(0,1fr)); padding-inline:0 }
  .headings { display:none }
  article > :first-child { grid-column:1 / -1 }
  .order button { justify-self:start }
}
</style>
