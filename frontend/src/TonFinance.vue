<script setup lang="ts">
import { computed, ref } from 'vue'
import { ArrowRight, ChevronLeft, Copy, RefreshCw, Search } from '@lucide/vue'
import { stamp } from './business'
import { coins, failureText, toman } from './ton'
import { useListing } from './useListing'
import CostBreakdown from './CostBreakdown.vue'
import Pager from './Pager.vue'
import TonReview from './TonReview.vue'

const props = defineProps<{ type: 'orders' | 'deposits'; csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const stages: Record<string, string> = {
  quoted: 'پیش‌فاکتور', cancelled: 'لغو شده', expired: 'مهلت تموم شده', reserved: 'رزرو شده',
  unknown: 'نتیجه نامشخصه', delivered: 'تحویل شد', failed: 'ارسال نشد',
}
const outcomes: Record<string, string> = {
  open: 'منتظر واریز', credited: 'اعتبار ثبت شد', expired: 'مهلت تموم شده', memo: 'شناسه درست نیست',
  amount: 'مقدار فرق داره', late: 'واریز دیرهنگام', early: 'واریز قبل از صدور', destination: 'مقصد اشتباهه',
  duplicate: 'واریز تکراری', invalid: 'دریافت معتبر نیست',
}
interface Order {
  id: string; payment_id: string; nano: string; total: string; state: string; at: string
  paid: string | null; cost: string | null; fee: string | null; fee_nano: string | null
  profit: string | null; receipt: string | null; breakdown?: Record<string, string> | null
}
interface Deposit {
  invoice_id: string | null; tx: string | null; state: string; at: string; nano: string | null
  expected_nano: string | null; amount: string | null; expires_at: string | null
}
interface Summary {
  stock: { nano: string; cost: string; held: string }; available: string; low_stock: boolean
  pending: string; held_toman: string; revenue: string; cost: string; fee: string
  profit: string; debited: string; issues: string; matches: boolean
}
const labels = props.type === 'orders' ? stages : outcomes
const query = ref(''), filter = ref(''), state = ref(''), selected = ref(''), copied = ref('')
const valid = computed(() => /^[0-9a-fA-F-]{0,64}$/.test(query.value.trim()))
const { data, loading, failure, retry, page, size } = useListing<Order | Deposit, { summary?: Summary }>(
  () => 'ton/' + props.type + '?' + new URLSearchParams({ q: filter.value, state: state.value }),
  () => emit('unauthorized'), 10, failureText)
const summary = computed(() => data.value?.summary)
const key = (row: Order | Deposit) => 'id' in row ? row.id : row.tx || row.invoice_id || ''
const detail = computed(() => data.value?.items.find(row => selected.value && key(row) === selected.value))
const difference = computed(() => {
  const row = detail.value
  if (!row || !('expected_nano' in row) || !row.expected_nano || !row.nano) return
  const delta = BigInt(row.nano) - BigInt(row.expected_nano)
  if (delta !== 0n) return { label: delta > 0n ? 'اضافه واریز' : 'کسری واریز', amount: coins(String(delta > 0n ? delta : -delta)) }
})
const refs = computed(() => {
  const d = detail.value
  if (!d) return []
  return ('id' in d
    ? [['شناسه سفارش', d.id], ['شناسه پرداخت', d.payment_id], ['شناسه انتقال', d.receipt]]
    : [['شناسه فاکتور', d.invoice_id], ['شناسه تراکنش', d.tx]])
    .filter((pair): pair is [string, string] => !!pair[1])
})
function search() {
  if (!valid.value) return
  filter.value = query.value.trim()
  retry.value++
}
function open(value = '') {
  copied.value = ''
  selected.value = value
  window.scrollTo(0, 0)
}
async function copy(value: string) {
  try {
    await navigator.clipboard.writeText(value)
    copied.value = 'کپی شد.'
  } catch {
    copied.value = 'نتونستیم کپی کنیم. شناسه رو انتخاب و کپی کنین.'
  }
}
</script>
<template>
  <p class="warning mb-4">این گزارش فقط برای حساب آزمایشی مالکه. مبلغ‌ها و انتقال‌ها آزمایشی هستن.</p>
  <div v-if="summary && !selected" class="stats">
    <div class="panel"><div><small>قابل فروش</small><strong dir="ltr">{{ coins(summary.available) }}</strong></div></div>
    <div class="panel"><div><small>اعتبار رزرو شده</small><strong>{{ toman(summary.held_toman) }}</strong></div></div>
    <div class="panel"><div><small>سود خالص</small><strong>{{ toman(summary.profit) }}</strong></div></div>
  </div>
  <p v-if="summary?.low_stock" class="warning mb-4">موجودی قابل فروش کمه. قبل از فروش، موجودی و رزروها رو بررسی کنین.</p>
  <p v-if="summary && !summary.matches" class="warning mb-4" role="alert">گزارش مالی با دفترکل نمی‌خونه. فروش رو متوقف کنین و سندها رو بررسی کنین.</p>
  <details v-if="summary && !selected" class="panel mb-4">
    <summary class="cursor-pointer font-bold">موجودی و تطبیق با دفترکل</summary>
    <div class="detail"><span>موجودی کل</span><bdi>{{ coins(summary.stock.nano) }}</bdi></div>
    <div class="detail"><span>رزرو خرید و کارمزد</span><bdi>{{ coins(summary.stock.held) }}</bdi></div>
    <div class="detail"><span>بهای دفتری موجودی</span><b>{{ toman(summary.stock.cost) }}</b></div>
    <div class="detail"><span>انتقال با نتیجه نامشخص</span><b>{{ summary.pending }}</b></div>
    <div class="detail"><span>جمع فروش</span><b>{{ toman(summary.revenue) }}</b></div>
    <div class="detail"><span>برداشت از اعتبار</span><b>{{ toman(summary.debited) }}</b></div>
    <div class="detail"><span>هزینه تامین</span><b>{{ toman(summary.cost) }}</b></div>
    <div class="detail"><span>هزینه ارسال</span><b>{{ toman(summary.fee) }}</b></div>
    <div class="detail"><span>مغایرت سندها</span><b>{{ summary.issues }}</b></div>
  </details>
  <section v-if="!selected" class="panel">
    <div class="split flex-wrap">
      <h2>{{ type === 'orders' ? 'سفارش‌های TON' : 'واریزهای TON' }}</h2>
      <span class="hint">ساعت‌ها به وقت تهرانه.</span>
    </div>
    <div class="split flex-wrap my-4">
      <form class="flex gap-2 grow max-w-md" @submit.prevent="search">
        <input v-model="query" type="search" maxlength="64" class="field text-sm" aria-label="جستجوی شناسه"
          :placeholder="type === 'orders' ? 'شناسه کامل سفارش یا پرداخت' : 'شناسه کامل فاکتور یا تراکنش'" :aria-invalid="!valid">
        <button class="btn white px-3" :disabled="!valid || loading" aria-label="جستجوی شناسه"><Search /></button>
      </form>
      <div class="flex gap-2 min-w-0">
        <select v-model="state" class="field text-sm" aria-label="وضعیت">
          <option value="">همه وضعیت‌ها</option>
          <option v-if="type === 'deposits'" value="review">صف بررسی</option>
          <option v-for="(label, item) in labels" :key="item" :value="item">{{ label }}</option>
        </select>
        <button class="btn white px-3" :disabled="loading" aria-label="دریافت دوباره" @click="retry++"><RefreshCw /></button>
      </div>
    </div>
    <p v-if="!valid" class="invalid">شناسه رو از رسید کپی کنین.</p>
    <p v-if="filter" class="my-3">نتیجه برای <bdi>{{ filter }}</bdi>
      <button class="text-brand" @click="filter = query = ''">پاک کردن جستجو</button></p>
    <p v-if="loading" role="status">داریم گزارش رو می‌گیریم…</p>
    <p v-else-if="failure" role="alert" class="warning">{{ failure }}</p>
    <template v-else-if="data?.items.length">
      <article v-for="row in data.items" :key="key(row)" class="entry">
        <div>
          <bdi class="select-all font-mono" dir="ltr">{{ key(row) }}</bdi>
          <small class="block text-muted">{{ stamp(row.at) }}</small>
        </div>
        <div>
          <bdi>{{ coins(row.nano ?? ('expected_nano' in row ? row.expected_nano : null)) }}</bdi>
          <small v-if="'total' in row" class="block">{{ toman(row.total) }}</small>
          <small v-else-if="row.state === 'credited'" class="block">{{ toman(row.amount) }}</small>
        </div>
        <span class="pill" :class="{ neutral: !['delivered', 'credited'].includes(row.state) }">{{ labels[row.state] }}</span>
        <button class="btn white" @click="open(key(row))">جزئیات<ChevronLeft /></button>
      </article>
      <Pager v-model="page" :total="data.total" :size="size" />
    </template>
    <p v-else>چیزی پیدا نکردیم. شناسه یا وضعیت رو بررسی کنین.</p>
  </section>
  <section v-else class="panel">
    <div class="split mb-4 flex-wrap">
      <h2>{{ type === 'orders' ? 'جزئیات سفارش' : 'جزئیات واریز' }}</h2>
      <button class="btn white" :disabled="pending" @click="open()"><ArrowRight />بازگشت</button>
    </div>
    <p v-if="loading" role="status">داریم وضعیت رو می‌گیریم…</p>
    <p v-else-if="!detail" class="warning">{{ failure || 'این مورد دیگه توی این فهرست نیست. برگردین و وضعیت رو بررسی کنین.' }}</p>
    <template v-else>
      <div class="split flex-wrap mb-3"><span class="pill">{{ labels[detail.state] }}</span><small>{{ stamp(detail.at) }} به وقت تهران</small></div>
      <div v-for="[title, reference] in refs" :key="title" class="detail flex-wrap">
        <span>{{ title }}</span><div class="flex items-center gap-2 min-w-0">
          <bdi class="select-all font-mono" dir="ltr">{{ reference }}</bdi>
          <button :aria-label="'کپی ' + title" class="p-2 text-brand" @click="copy(reference)"><Copy /></button>
        </div>
      </div>
      <p v-if="copied" class="hint" role="status">{{ copied }}</p>
      <template v-if="'id' in detail">
        <div class="detail"><span>مقدار خرید</span><bdi>{{ coins(detail.nano) }}</bdi></div>
        <div class="detail"><span>مبلغ سفارش</span><b>{{ toman(detail.total) }}</b></div>
        <div class="detail"><span>برداشت از اعتبار</span><b>{{ toman(detail.paid) }}</b></div>
        <CostBreakdown v-if="detail.breakdown" :parts="detail.breakdown" />
        <div class="detail"><span>هزینه تامین</span><b>{{ toman(detail.cost) }}</b></div>
        <div class="detail"><span>کارمزد شبکه</span><bdi>{{ coins(detail.fee_nano) }}</bdi></div>
        <div class="detail"><span>هزینه ارسال</span><b>{{ toman(detail.fee) }}</b></div>
        <div class="detail"><span>سود خالص</span><b>{{ toman(detail.profit) }}</b></div>
        <p v-if="detail.state === 'unknown'" class="warning mt-4">هنوز نتیجه انتقال مشخص نیست. دوباره ارسال نکنین و اعتبار رو آزاد نکنین.</p>
      </template>
      <template v-else>
        <div class="detail"><span>مقدار فاکتور</span><bdi>{{ coins(detail.expected_nano) }}</bdi></div>
        <div class="detail"><span>مقدار دریافتی</span><bdi>{{ coins(detail.nano) }}</bdi></div>
        <div v-if="difference" class="detail"><span>{{ difference.label }}</span><bdi>{{ difference.amount }}</bdi></div>
        <div class="detail"><span>مبلغ فاکتور</span><b>{{ toman(detail.amount) }}</b></div>
        <div class="detail"><span>اعتبار ثبت شده برای این واریز</span><b>{{ detail.state === 'credited' ? toman(detail.amount) : 'ثبت نشده' }}</b></div>
        <div v-if="detail.expires_at" class="detail"><span>پایان مهلت</span><b>{{ stamp(detail.expires_at) }}</b></div>
        <p v-if="!['credited','open','expired'].includes(detail.state)" class="warning mt-4">مالکیت و مبلغ واریز رو بررسی کنین. تا وقتی نتیجه مشخص نشده، اعتبار دستی ندین.</p>
      </template>
      <button class="btn mt-4" :disabled="pending" @click="retry++">بررسی دوباره وضعیت</button>
      <TonReview v-if="'tx' in detail && detail.tx && !['credited', 'open', 'expired'].includes(detail.state)"
        :key="detail.tx" :tx="detail.tx" :nano="detail.nano" :csrf="csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
    </template>
  </section>
</template>
<style scoped>
.entry { display: grid; grid-template-columns: minmax(0,2fr) 1fr 1fr auto; gap: 10px; align-items: center;
  border-bottom: 1px solid var(--color-line); padding: 15px 0; font-size: 14px; }
.entry > * { min-width: 0; }
.entry .pill { justify-self: start; white-space: normal; }
.detail { flex-wrap: wrap; }
.stats strong { font-size: 17px; }
@media(max-width: 820px), (min-width: 971px) and (max-width: 1100px) {
  .entry { grid-template-columns: repeat(2, minmax(0,1fr)); }
  .stats strong { font-size: 13px; }
}
@media(max-width: 560px) {
  .entry { grid-template-columns: 1fr auto; }
  .entry > :first-child { grid-column: 1/-1; font-size: 13px; }
  .entry .btn { grid-column: 1/-1; }
}
</style>
