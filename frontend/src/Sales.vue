<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { CircleStop, RefreshCw, ShieldCheck } from '@lucide/vue'
import { ApiError, request } from './api'
import { latin, stamp } from './business'
import { number, stages } from './services'
import { failureText, toman } from './ton'
import CostBreakdown from './CostBreakdown.vue'
import { conversion, supplyTotal } from './tonOperations'
import SalesApproval from './SalesApproval.vue'
import { actions, applyPatch, ceilings, changes, circuit, directFields, directPrices, directRows, draft, keys, kinds, parseSupply, payment, periods, policyFields, rateLabel,
  pricing, products, remainder, salesLink, scale, sections, sectionValue, shared, FieldError, supplyFields, supplyMethod, supplyRows, tolerance, ton, unit, validate,
  type Change, type Kind, type Order, type Policy, type ReviewRow, type SalesMemory, type SalesReport, type SalesSection, type Supply } from './sales'

const props = defineProps<{ csrf: string; memory: SalesMemory }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: []; device: [] }>()
const tabs = {
  overview: 'خرید از فرگمنت', connection: 'وضعیت اتصال', wallet: 'موجودی کیف خرید',
  products: 'خدمات و قیمت فروش', limits: 'محدودیت برداشت و پرداخت', drift: 'کنترل تغییر قیمت',
  circuit: 'توقف خودکار', approvals: 'سفارش‌های منتظر تایید من', follow: 'سفارش‌های نیازمند بررسی',
  costs: 'گزارش هزینه و سود', history: 'سابقه تغییرات',
}
type Tab = keyof typeof tabs
const data = shallowRef<SalesReport>(), form = ref<Policy>()
const start = salesLink(location.hash)
const tab = ref<Tab>(start?.id ? 'follow' : 'overview'), detail = ref(start?.id ?? '')
const selected = ref<Kind | 'direct'>('stars'), query = ref(''), stopping = ref(false)
const error = ref(''), success = ref(''), stale = ref(false), checked = ref('')
const review = shallowRef<{ change: Change; rows: ReviewRow[] }>()
const kind = computed(() => selected.value === 'direct' ? 'stars' : selected.value)
const product = computed(() => form.value!.products[kind.value])
const fixed = ref<Record<Kind, boolean>>({ stars: false, premium: false, giveaway_stars: false, giveaway_premium: false })
const productFields = computed(() => {
  const limits = keys(pricing).filter(k => k.endsWith('_units') || k === 'max_fee_toman')
  const excluded = fixed.value[kind.value] ? 'markup_bps' : 'markup_toman'
  return data.value?.trial ? [limits, keys(pricing).filter(k => !limits.includes(k) && k !== excluded)] : [limits]
})
const reasons: Record<string, string> = {
  unconfigured: 'آماده‌سازی فروش کامل نشده.', manual: 'توقف دستی مالک', security: 'مغایرت امنیتی',
  failures: 'خطاهای مالی پیاپی', '': 'بدون توقف',
}
const outcomes: Record<string, string> = {
  wait: 'منتظر تایید شماست', limit: 'به سقف مجاز نزدیک شدیم', approved: 'مالک تایید کرده', declined: 'مالک رد کرده',
  unknown: 'نتیجه قطعی نرسیده', transfer: 'پرداخت ثبت شده و منتظر تایید تحویلیم', failures: 'پرداخت یا تحویل با خطا روبرو شده',
  security: 'اطلاعات پرداخت با سفارش یکی نیست', delivered: 'تحویل تایید شده', rejected: 'تحویل رد شده',
  customer_recheck: 'پیگیری دوباره همین سفارش در صفه', customer_report: 'انتقال تون نهایی شده و پذیرش گزارش فرگمنت در حال بررسیه',
  customer_broadcast: 'نتیجه انتقال تون هنوز قطعی نیست', customer_settling: 'مدارک پرداخت و تسویه در حال بررسیه',
  customer_void: 'مهلت فاکتور بدون ارسال تموم شد و مبلغ به کیف مشتری برگشت',
  expired: 'مهلت سفارش تموم شده', price: 'هزینه سفارش تغییر کرده', paused: 'پرداخت تازه متوقفه', unavailable: 'خدمت در دسترس نیست',
}
function orderState(item: Order) {
  if (item.recipient === 'customer' && item.state === 'delivered' && item.completion !== 'independent_receipt')
    return 'تکمیل شد'
  return stages[item.state]
}
function lastOutcome(item: Order) {
  if (item.recipient === 'customer') {
    if (item.completion === 'chain_and_accepted') return 'انتقال نهایی تون و پذیرش گزارش پرداخت توسط فرگمنت'
    if (item.completion === 'independent_receipt') return 'رسید مستقل تحویل ثبت شده'
    if (item.state === 'delivered') return 'تسویه ثبت شده'
    if (item.state === 'unknown') return outcomes[item.reason] ?? 'پرداخت یا پذیرش گزارش در حال بررسیه'
    if (item.state === 'reserved') return 'مبلغ مشتری کسر شده و سفارش در صفه'
  }
  return outcomes[item.reason] ?? 'هنوز نتیجه‌ای ثبت نشده'
}
const configured = computed(() => data.value?.ready === true)
const brokerStatus = computed(() => {
  const states = data.value?.products
  const names = [states?.stars && 'استارز', states?.premium && 'پرمیوم'].filter(Boolean)
  return data.value?.connected && names.length ? 'آماده برای ' + names.join(' و ') : 'آمادگی تأیید نشده'
})
const current = computed(() => tab.value === 'limits' || tab.value === 'drift' || tab.value === 'circuit'
  ? tab.value : selected.value)
const prepared = computed(() => products.filter(k => data.value?.value.products[k].enabled))
const fieldError = shallowRef<FieldError>()
const warning = ref('')
const uncertain = shallowRef(props.memory.uncertain)
const blocked = computed(() => !!uncertain.value || stale.value)
const reason = computed(() => data.value?.cause === 'unconfigured' && configured.value
  ? 'تنظیمات آماده‌ست و منتظر تایید شروع هستیم.'
  : reasons[data.value?.cause ?? ''] ?? 'پرداخت نیاز به بررسی داره.')
const policyKeys = computed(() => tab.value === 'limits' ? keys(ceilings) : tab.value === 'drift' ? keys(tolerance) :
  tab.value === 'circuit' ? keys(circuit) : [])
const supply = ref<Supply>(emptySupply())
const supplyKeys = computed(() => keys(supplyFields).filter(k => supply.value.method === 'usdt' ||
  !conversion(k)))
const rows = computed(() => data.value?.orders ?? [])
const approvals = computed(() => rows.value.filter(o => o.needs_approval))
const needsReview = computed(() => rows.value.filter(o => o.state === 'unknown' || o.state === 'reserved' && !o.needs_approval))
const visible = computed(() => tab.value === 'approvals' ? approvals.value : tab.value === 'follow' ? needsReview.value : rows.value)
const order = computed(() => rows.value.find(o => o.id === detail.value))
const available = computed(() => data.value ? ton(remainder(remainder(data.value.stock.nano, data.value.stock.held), data.value.value.direct.reserve_nano)) : '—')
const previous = computed(() => data.value?.history.map((change, i, rows) => ({
  ...change, title: actions[change.action as keyof typeof actions] ?? reasons[change.action] ?? 'تغییر وضعیت',
  rows: rows[i + 1] ? changes(rows[i + 1].value, change.value,
    change.section && !rows[i + 1].completed.includes(change.section) ? change.section : undefined) : [],
})) ?? [])
let active: AbortController | undefined

function emptySupply(): Supply {
  return { method: 'ton', source: '', nano: '', purchase_toman: '', trade_toman: '0', withdrawal_toman: '0',
    conversion_toman: '0', other_toman: '0', reference_toman: '', usdt_micro: '' }
}
function clear() {
  fieldError.value = undefined
  warning.value = ''
  if (!stale.value) error.value = ''
  success.value = ''
}
function overview(target: Tab) {
  if (pending.value || review.value) return
  clear()
  if (detail.value) {
    detail.value = query.value = ''
    void sync()
  }
  tab.value = target
}
function resetSection() {
  const k = current.value
  applyPatch(form.value!, k, sectionValue(draft(data.value!.value), k))
  if (tab.value === 'products' && k !== 'direct') fixed.value[kind.value] = product.value.markup_toman !== '0'
  clear()
}
function edits(): SalesMemory['draft'] {
  if (!data.value || !form.value) return props.memory.draft
  const before = draft(data.value.value)
  const changes: Partial<Record<SalesSection, ReturnType<typeof sectionValue>>> = {}
  for (const k of keys(sections)) {
    const patch = sectionValue(form.value, k)
    if (JSON.stringify(patch) !== JSON.stringify(sectionValue(before, k)) ||
        ('enabled' in patch && fixed.value[k as Kind] !== (before.products[k as Kind].markup_toman !== '0')))
      changes[k] = patch
  }
  return { changes, fixed: { ...fixed.value }, current: tab.value === 'products' || policyKeys.value.length ? current.value : undefined }
}
function savedMessage(section: SalesSection) {
  return (section in kinds ? 'تنظیمات ' : '') + sections[section] + ' ذخیره شد.'
}
function sending() {
  const change = review.value?.change
  if (!change?.section || !change.change_id) return
  uncertain.value = { section: change.section, revision: change.revision, change_id: change.change_id,
    snapshot: JSON.stringify(sectionValue(form.value!, change.section)) }
}
function unconfirmed() {
  review.value = undefined
  window.scrollTo(0, 0)
}
function accept(next: SalesReport, msg = '', saved?: SalesSection, reconcile = false) {
  if (typeof next.trial !== 'boolean' || (!next.trial && !next.sales_revision) || typeof next.connected !== 'boolean' || !Array.isArray(next.completed) || typeof next.ready !== 'boolean') {
    data.value = undefined
    error.value = 'دامنه فروش تایید نشد.'
    return
  }
  const scope = String(next.trial) + '/' + (next.sales_revision ?? '')
  const switched = !!props.memory.scope && props.memory.scope !== scope
  props.memory.scope = scope
  if (switched) {
    uncertain.value = undefined
    review.value = undefined
    selected.value = 'stars'
    warning.value = 'دامنه فروش تغییر کرده. تنظیمات رو دوباره بررسی کنین.'
  }
  const local = switched ? undefined : edits()
  const check = uncertain.value
  if (check && reconcile) {
    const applied = next.history.some(h => h.action === 'configure' && h.change_id === check.change_id &&
      h.section === check.section && BigInt(h.revision) > BigInt(check.revision))
    if (applied) {
      msg = savedMessage(check.section) + ' نتیجه از سابقه تایید شد.'
      if (JSON.stringify(local?.changes[check.section]) === check.snapshot) saved = check.section
    } else warning.value = 'ثبت این تغییر توی سابقه تایید نشد. ورودی‌ها رو با آخرین نسخه مقایسه کنین و برای ثبت دوباره تایید بدین.'
    uncertain.value = undefined
  }
  if (!data.value && !detail.value && local?.current) {
    const k = local.current
    if (k === 'limits' || k === 'drift' || k === 'circuit') tab.value = k
    else { selected.value = k; tab.value = 'products' }
  }
  const merged = draft(next.value)
  for (const k of products) fixed.value[k] = merged.products[k].markup_toman !== '0'
  if (local) for (const k of keys(local.changes)) {
    if (k === saved) continue
    applyPatch(merged, k, local.changes[k]!)
    if (k in kinds) fixed.value[k as Kind] = local.fixed[k as Kind]
  }
  data.value = next
  form.value = merged
  supply.value = emptySupply()
  review.value = undefined
  checked.value = stamp(new Date().toISOString())
  stale.value = false
  error.value = ''
  success.value = msg
}
function complete(next: SalesReport) {
  const section = review.value?.change.section
  uncertain.value = undefined
  clear()
  tab.value = 'overview'
  detail.value = query.value = ''
  accept(next, section ? savedMessage(section) : 'تغییر ثبت شد.', section)
  window.scrollTo(0, 0)
}
async function sync(method: 'refresh' | 'stop' | 'status' = 'refresh') {
  if (stopping.value || (pending.value && method !== 'stop')) return
  active?.abort()
  const control = active = new AbortController()
  clear()
  review.value = undefined
  stopping.value = method === 'stop'
  pending.value = true
  try {
    const path = method === 'refresh' ? 'sales' + (detail.value ? '?order_id=' + detail.value : '') : 'sales/' + method
    const body = method === 'refresh' ? undefined : method === 'stop' ? {} : { order_id: detail.value }
    const next = await request<SalesReport>(path, body, props.csrf, control.signal)
    if (control.signal.aborted) return
    if (method === 'stop') {
      detail.value = query.value = ''
      tab.value = 'overview'
      if (!next.paused) throw new Error()
    }
    accept(next, method === 'stop' ? 'پرداخت تازه متوقف شد. پیگیری سفارش‌های قبلی ادامه داره.' :
      method === 'status' ? 'وضعیت همین سفارش بررسی شد. این بررسی پرداخت تازه‌ای انجام نمی‌ده.' : '', undefined, method === 'refresh')
  } catch (e) {
    if (control.signal.aborted) return
    stale.value = true
    error.value = method === 'stop' ? 'توقف پرداخت تایید نشد. وضعیت رو دوباره بررسی کنین.' : failureText(e)
    if (e instanceof ApiError && e.status === 403 && detail.value && method !== 'stop') {
      detail.value = query.value = ''
      error.value = 'سفارش پیدا نشد یا بهش دسترسی ندارین.'
    } else if (e instanceof ApiError && [401, 403].includes(e.status)) { pending.value = false; emit('unauthorized') }
  } finally {
    if (!control.signal.aborted) { pending.value = false; stopping.value = false }
  }
}
onBeforeUnmount(() => {
  active?.abort()
  props.memory.draft = edits()
  props.memory.uncertain = uncertain.value
})
onMounted(() => {
  if (start?.status) history.replaceState(history.state, '', '#sales/' + start.id)
  void sync(start?.status ? 'status' : 'refresh')
})

function inspect(id: string) {
  const normalized = salesLink('#sales/' + latin(id))?.id
  if (!normalized) { error.value = 'کد پیگیری کامل سفارش رو وارد کنین.'; return }
  detail.value = normalized
  void sync()
}
function confirm(action: Change['action'], rows: ReviewRow[], extra: Partial<Change> = {}) {
  if (pending.value || blocked.value || review.value || !data.value) return
  clear()
  if (!rows.length) { error.value = 'چیزی تغییر نکرده.'; return }
  if (!data.value.trial) rows = [{ label: 'دامنه', before: 'واقعی', after: 'واقعی' }, ...rows.map(row => ({...row,label:row.label.replace('آزمایشی','واقعی')}))]
  review.value = { change: { action, confirmed: true, reason: '', revision: data.value.revision, ...(data.value.sales_revision ? { trial: data.value.trial, sales_revision: data.value.sales_revision } : {}), ...extra }, rows }
  window.scrollTo(0, 0)
}
function configure(section: SalesSection, previous?: Policy) {
  clear()
  try {
    const report = data.value!
    const patch = validate(previous ? draft(previous) : form.value!, section, fixed.value[kind.value])
    const next = { ...report.value, products: { ...report.value.products } }
    applyPatch(next, section, patch)
    const first = !report.completed.includes(section) && (!('enabled' in patch) || patch.enabled ||
      keys(pricing).some(k => patch[k] !== '0'))
    confirm('configure', changes(report.value, next, first ? section : undefined),
      { section, change_id: crypto.randomUUID(), value: patch })
  } catch (e) {
    if (!(e instanceof FieldError) || previous) {
      error.value = e instanceof FieldError ? e.message : 'مرور امن ممکن نیست. اتصال امن پنل رو بررسی کنین.'
      return
    }
    fieldError.value = e
    void nextTick(() => {
      const input = document.querySelector<HTMLInputElement>('.sales input[aria-invalid="true"]')
      input?.focus({ preventScroll: true })
      input?.scrollIntoView({ block: 'center' })
    })
  }
}
function addSupply() {
  try {
    const next = parseSupply(supply.value)
    const { nano: stock, cost, held } = data.value!.stock
    if (held !== '0') throw new Error('اول باید تکلیف سفارش‌های باز روشن بشه.')
    if (BigInt(stock) + BigInt(next.nano) >= 2n ** 63n || BigInt(cost) + supplyTotal(next) >= 2n ** 63n)
      throw new Error('جمع موجودی یا هزینه بیشتر از حد مجازه.')
    if (data.value!.supplies.some(s => s.source.toUpperCase() === next.source.toUpperCase()))
      throw new Error('این شناسه تامین قبلا ثبت شده.')
    confirm('supply', [{ label: 'موجودی کیف خرید', before: ton(stock), after: ton(String(BigInt(stock) + BigInt(next.nano))) },
      ...supplyRows(next).map(([label, after]) => ({ label, before: '—', after }))], { supply: next })
  } catch (e) { error.value = (e as Error).message }
}
function resume() {
  confirm('resume', [{ label: 'پرداخت تازه', before: 'متوقف · ' + reason.value, after: configured.value
    ? 'رفع توقف خرید فرگمنت در محدوده تنظیمات و مجوز سرور'
    : 'رفع توقف ارسال تون طبق تنظیمات قبلی · خرید فرگمنت تا تکمیل تنظیمات و تایید جدا بسته می‌مونه' }])
}
function decide(item: Order, action: 'approve' | 'reject') {
  confirm(action, [
    { label: 'وضعیت این سفارش', before: 'منتظر تایید', after: action === 'approve' ? 'بررسی سقف‌ها پیش از ارسال' : 'رد پیش از ارسال' },
    ...[['کد', item.id], ['خدمت', kinds[item.kind]], ['مقدار', payment(item)], ['مقصد', item.recipient],
      ...(item.winners ? [['تعداد برندگان', number(item.winners)]] : []),
      ['مبلغ مشتری', toman(item.total)], ['اصل فاکتور', ton(item.nano)], ['تخمین هزینه شبکه', ton(item.fee_estimate)]]
      .map(([label, after]) => ({ label, before: '—', after })),
  ], { order_id: item.id })
}
</script>

<template>
  <div class="sales">
    <header class="split flex-wrap mb-4">
      <div><h1>مدیریت فروش</h1><p>خرید مستقیم از فرگمنت با تون · {{ data?.trial === false ? 'دامنه واقعی · مجوز فروش در سرور' : 'آزمایش مجاز' }}</p></div>
      <div class="flex flex-wrap gap-2">
        <button class="btn white" v-if="!review" :disabled="pending" @click="emit('device')"><ShieldCheck />امنیت حساب</button>
        <button class="btn urgent" :disabled="stopping" @click="sync('stop')"><CircleStop />توقف فوری پرداخت‌ها</button>
      </div>
    </header>
    <div v-if="error && (!data || stale)" class="warning mb-4" role="alert">{{ error }}
      <button class="underline" :disabled="pending" @click="sync()">گرفتن وضعیت تازه</button></div>
    <p v-if="warning" class="warning mb-4" role="alert">{{ warning }}</p>
    <p v-if="success" class="success mb-4" role="status">{{ success }}</p>
    <p v-if="!data && !error" role="status">داریم اطلاعات فروش رو می‌گیریم…</p>
    <div class="warning mb-4" role="alert" v-if="uncertain && !review">
      جواب ثبت {{ sections[uncertain.section] }} نرسید. عددها رو نگه داشتیم. اول نتیجه همین تغییر رو بررسی کنین.
      <button class="btn white" :disabled="pending" @click="sync()">بررسی نتیجه ثبت</button>
    </div>
    <SalesApproval v-if="review" :change="review.change" :rows="review.rows" :csrf="csrf"
      v-model:pending="pending" @cancel="review = undefined" @reload="sync()" @saved="complete"
      @sending="sending" @uncertain="unconfirmed" @rejected="uncertain = undefined"
      @unauthorized="emit('unauthorized')" />
    <template v-else-if="data && form">
      <div v-if="data.setup" class="warning mb-4">فروش و پرداخت بسته‌ست. فقط تنظیمات و سند تأمین واقعی رو با دقت ثبت کنین.</div>
      <div v-else-if="data.paused" class="warning mb-4 split flex-wrap">
        <span>پرداخت تازه فرگمنت متوقفه · {{ reason }} پیگیری‌های قبلی ادامه دارن.
          <template v-if="data.trial && data.cause !== 'unconfigured'">ارسال تازه تون هم متوقفه.</template>
          <template v-if="!configured && data.cause === 'manual'">ازسرگیری فعلا فقط روی ارسال تون اثر داره.</template>
          <template v-else-if="!configured">برای خرید مستقیم، محدودیت‌ها، توقف خودکار و حداقل یک خدمت رو تکمیل کنین.</template>
        </span>
        <button class="btn white" :disabled="pending || blocked || (!configured && data.cause !== 'manual')" @click="resume">ازسرگیری پرداخت‌ها</button>
      </div>
      <div class="subnav desktop-sales">
        <button v-for="(title,id) in tabs" :key="id" :disabled="pending" :aria-current="tab === id ? 'page' : undefined"
          @click="overview(id)">{{ title }}</button>
      </div>
      <select class="field mobile-sales mb-4" aria-label="بخش مدیریت فروش" :value="tab" :disabled="pending"
        @change="overview(($event.target as HTMLSelectElement).value as Tab)">
        <option v-for="(title,id) in tabs" :key="id" :value="id">{{ title }}</option>
      </select>
      <fieldset :disabled="pending" class="min-w-0">
        <div class="split mb-4 flex-wrap"><h2>{{ tabs[tab] }}</h2>
          <span class="pill neutral">نسخه {{ number(data.revision) }} · {{ data.trial ? 'آزمایشی' : 'واقعی' }}</span></div>
        <section v-if="tab === 'overview'" class="panel mb-4">
          <h3>آماده‌سازی فروش</h3>
          <div class="detail" v-for="(label,k) in shared" :key="k">
            <span>{{ label }}</span>
            <b>{{ data.completed.includes(k) ? 'تکمیل شده' : 'ثبت نشده' }}</b>
          </div>
          <div class="detail">
            <span>خدمات و قیمت فروش</span>
            <b>{{ prepared.length ? number(String(prepared.length)) + ' خدمت آماده' : 'بدون خدمت آماده' }}</b>
          </div>
          <p v-if="!configured" class="hint mt-3">برای خرید مستقیم، محدودیت‌ها، توقف خودکار و حداقل یک خدمت رو تکمیل کنین.
            ثبت هر بخش جداست. شروع پرداخت به تایید جداگانه نیاز داره.</p>
          <p v-else-if="data.paused && !data.setup" class="hint mt-3">تنظیمات کامل شده. برای شروع، وضعیت توقف رو بررسی و ازسرگیری رو جدا تایید کنین.</p>
          <div class="actions"><button class="btn white" @click="overview('products')">رفتن به خدمات و قیمت فروش</button></div>
        </section>
        <div v-if="tab === 'overview' || tab === 'wallet'" class="stats">
          <div class="panel"><div><small>موجودی کیف خرید</small><strong><bdi>{{ ton(data.stock.nano) }}</bdi></strong></div></div>
          <div class="panel"><div><small>تعهد سفارش‌های باز</small><strong><bdi>{{ ton(data.stock.held) }}</bdi></strong></div></div>
          <div class="panel"><div><small>قابل خرج برای خرید مستقیم</small><strong><bdi>{{ available }}</bdi></strong></div></div>
        </div>
        <div v-if="tab === 'overview'" class="grid lg:grid-cols-2 gap-4">
          <section class="panel">
            <h2>وضعیت سفارش‌ها</h2>
            <p class="hint">توقف فوری، خرید تازه از فرگمنت و ارسال تازه تون رو با هم متوقف می‌کنه.</p>
            <div class="detail"><span>منتظر تایید شما</span>{{ number(String(approvals.length)) }}</div>
            <div class="detail"><span>نیازمند بررسی</span>{{ number(String(needsReview.length)) }}</div>
            <div class="actions">
              <button class="btn" @click="overview('approvals')">مشاهده درخواست‌ها</button>
              <button class="btn white" @click="overview('follow')">بررسی نتیجه پرداخت</button>
            </div>
          </section>
          <section class="panel">
            <h2>خرید از فرگمنت</h2>
            <div class="detail"><span>اتصال بیرونی</span>{{ data.trial ? 'قطع · شبیه‌سازی' : brokerStatus }}</div>
            <div v-for="(name,k) in kinds" :key="k" class="detail">
              <span>{{ name }}</span>{{ !data.value.products[k].enabled ? 'خاموش' :
                data.paused || !configured ? 'آماده · پرداخت متوقفه' : 'فعال در سیاست این دامنه' }}</div>
            <div class="actions">
              <button class="btn white" @click="overview('limits')">تنظیم سقف‌ها</button>
            </div>
          </section>
        </div>
        <section v-else-if="tab === 'connection'" class="panel">
          <h3>مسیر مستقیم فرگمنت</h3>
          <div class="detail"><span>وضعیت اتصال بیرونی</span>{{ data.trial ? 'غیرفعال' : brokerStatus }}</div>
          <div class="detail"><span>آخرین بررسی پنل به وقت تهران</span>{{ checked }}</div>
          <div v-if="data.trial" class="detail"><span>آخرین پاسخ واقعی فرگمنت</span>ثبت نشده</div>
          <p v-if="!data.trial" class="warning mt-4">آمادگی اتصال مجوز فروش نیست. دامنه مجاز و دلیل توقف را در منوی خصوصی سرور بررسی کنید.</p>
          <p v-else class="warning mt-4">فقط وضعیت محلی رو می‌خونیم. دسترسی خرید واقعی تایید نشده. اطلاعات ورود یا کیف پول وارد نکنین.</p>
          <button class="btn mt-5" @click="sync()"><RefreshCw />بررسی وضعیت</button>
        </section>
        <template v-else-if="tab === 'wallet'">
          <section class="panel">
            <h3>ثبت تامین عمده {{ data.trial ? "آزمایشی" : "واقعی" }}</h3>
            <p>فقط سابقه تهیه موجودی رو ثبت می‌کنین. هیچ انتقال، تبدیل یا خرید واقعی انجام نمی‌شه. موجودی این بخش مخصوص خرید فرگمنت در همین دامنه است.</p>
            <div class="detail"><span>ارزش دفتری موجودی</span>{{ toman(data.stock.cost) }}</div>
            <div class="fields">
              <label>روش تهیه<select class="field" v-model="supply.method">
                <option value="ton">خرید مستقیم تون</option><option value="usdt">خرید تتر و تبدیل به تون</option></select></label>
              <label>شناسه یکتای تامین<input class="field" v-model="supply.source" maxlength="64" dir="ltr" autocomplete="off">
                <small>{{ data.trial ? 'از شناسه ساختگی استفاده کنین.' : 'شناسه یکتای این نوبت تامین رو وارد کنین.' }} اطلاعات خصوصی ننویسین.</small></label>
              <label v-for="k in supplyKeys" :key="k">{{ supplyFields[k][0] }} {{ k.endsWith('_toman') ? '(تومان)' : '' }}
                <input class="field" inputmode="decimal" maxlength="30" dir="ltr" v-model="supply[k]"><small>{{ supplyFields[k][1] }}</small></label>
            </div>
            <p class="hint">اختلاف با نرخ مرجع فقط برای گزارشه. هزینه‌ای که در مبلغ اصلی هست رو دوباره ثبت نکنین.</p>
            <div v-if="data.stock.held !== '0'" class="warning mt-4">تا وقتی موجودی رزرو شده، ثبت تامین بسته‌ست.
              <button class="underline" @click="sync()">گرفتن وضعیت تازه</button></div>
            <button v-else class="btn mt-4" :disabled="blocked" @click="addSupply">مرور تامین</button>
          </section>
          <section class="panel mt-4">
            <h3>سابقه تهیه موجودی</h3>
            <p v-if="!data.supplies.length">هنوز تامین ثبت نشده.</p>
            <details v-for="item in data.supplies" :key="item.source" class="py-3">
              <summary>{{ supplyMethod(item.method) }} · {{ stamp(item.at) }} · <bdi>{{ ton(item.nano) }}</bdi></summary>
              <div v-for="[name, value] in supplyRows(item)" :key="name" class="detail"><span>{{ name }}</span><bdi>{{ value }}</bdi></div>
              <div class="detail"><span>دلیل</span>{{ item.reason }}</div>
            </details>
          </section>
        </template>
        <section v-else-if="tab === 'products' || policyKeys.length" class="panel">
          <p class="hint mb-4">{{ sections[current] }} · {{ data.completed.includes(current) ? 'ثبت شده' : current === 'direct' ? 'پیش‌فرض' : 'ثبت نشده' }}</p>
          <p v-if="tab !== 'products'" class="hint">فقط مقدارهای همین بخش رو بررسی می‌کنیم. صفر به معنی نامحدود نیست.</p>
          <template v-if="tab === 'products'">
            <div class="fields">
              <label>خدمت<select class="field" v-model="selected" @change="clear">
                <option value="direct">{{ sections.direct }}</option>
                <option v-for="(name,k) in kinds" :key="k" :disabled="!data.trial && k.startsWith('giveaway')" :value="k">{{ name }}</option></select></label>
              <label v-if="selected !== 'direct'">فروش {{ data.trial ? "آزمایشی" : "واقعی" }}<select class="field" v-model="product.enabled" @change="clear">
                <option :value="false">خاموش</option><option :value="true">روشن</option></select>
                <small>روشن بودن این خدمت فقط با تکمیل تنظیمات و رفع توقف اثر داره. پیگیری سفارش‌های باز ادامه پیدا می‌کنه.</small></label>
            </div>
            <template v-if="selected === 'direct'">
              <p>پیشنهاد مشتری ۶۰ ثانیه ثابته. هزینه بر اساس رقم بیشتر بین بهای موجودی و جایگزینی محاسبه می‌شه. بین سود درصدی و حداقل سود هم فقط رقم بیشتر اعمال می‌شه.</p>
              <p class="hint mt-2">حاشیه نوسان یک بار به نسبت هزینه اضافه می‌شه. برای خاموش کردنش صفر بنویسین. تغییر قیمت روی پیشنهاد قبلی اثر نداره.</p>
              <template v-for="(name,row) in directRows" :key="row">
                <h3 class="mt-4">{{ name }}</h3>
                <div class="fields">
                  <label v-for="(field,k) in directPrices" :key="k">{{ field[0] }}
                    <input class="field" :aria-label="name + ' · ' + field[0]" :inputmode="scale(k) ? 'decimal' : 'numeric'" maxlength="22" dir="ltr" v-model="form.direct[row][k]"
                      :aria-invalid="fieldError?.key === row + '.' + k" :aria-describedby="fieldError?.key === row + '.' + k ? 'sales-error' : undefined" @input="clear">
                    <small v-if="fieldError?.key === row + '.' + k" id="sales-error" role="alert">{{ fieldError.message }}</small>
                  </label>
                </div>
              </template>
              <h3>نرخ روز و موجودی تامین</h3>
              <div class="fields">
                <label v-for="(field,k) in directFields" :key="k">{{ field[0] }}
                  <input class="field" :inputmode="scale(k) ? 'decimal' : 'numeric'" maxlength="30" dir="ltr" v-model="form.direct[k]"
                    :aria-invalid="fieldError?.key === k" :aria-describedby="fieldError?.key === k ? 'sales-error' : undefined" @input="clear">
                  <small v-if="fieldError?.key === k" id="sales-error" role="alert">{{ fieldError.message }}</small>
                  <small>{{ field[1] }}</small>
                </label>
              </div>
            </template>
            <template v-else>
              <p v-if="kind.startsWith('giveaway')" class="warning">خرید فقط برای بسته‌ست. شروع قرعه‌کشی در تلگرام با مدیر کاناله.
                محدودیت اینجا برای تعداد برنده‌هاست. ترکیب بسته هم باید تایید بشه.
                <template v-if="selected === 'giveaway_stars'">در آزمایش برای هر برنده حداقل ۱۰۰ استارز و حداکثر ۱۰٬۰۰۰ برنده برای کل بسته در نظر می‌گیریم.</template>
                <template v-else>در آزمایش برای دوره‌های ۳، ۶ و ۱۲ ماهه تا ۲۴٬۰۰۰ برنده قابل انتخابه.</template>
              </p>
              <p v-else-if="selected === 'premium'">فقط اشتراک ۳، ۶ و ۱۲ ماهه در بازه انتخابی بررسی می‌شه.</p>
              <p v-else>بازه از ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ استارزه.</p>
              <p v-if="!kind.startsWith('giveaway')" class="hint">برای تنظیم سود، حاشیه و نرخ از همین فهرست «قیمت خرید مستقیم مشتری» رو انتخاب کنین. مهلت تایید مشتری همیشه ۶۰ ثانیه‌ست.</p>
              <template v-for="(fields,group) in productFields" :key="group">
                <h3 v-if="group === 1 && !kind.startsWith('giveaway')">فقط برای روش قبلی آزمایش</h3>
                <div class="fields">
                  <label v-if="group === 1">روش تعیین سود<select class="field" v-model="fixed[kind]" @change="product.markup_bps = product.markup_toman = '0'; clear()">
                    <option :value="false">درصدی</option><option :value="true">مبلغ ثابت هر سفارش</option></select></label>
                  <label v-for="k in fields" :key="k">{{ pricing[k][0] }} {{ k.endsWith('_units') ? '(' + unit(kind) + ')' : '' }}
                    <input class="field" :inputmode="scale(k) ? 'decimal' : 'numeric'" maxlength="22" dir="ltr" v-model="product[k]"
                      :aria-invalid="fieldError?.key === k" :aria-describedby="fieldError?.key === k ? 'sales-error' : undefined" @input="clear">
                    <small v-if="fieldError?.key === k" id="sales-error" role="alert">{{ fieldError.message }}</small>
                    <small>{{ pricing[k][1] }}</small></label>
                </div>
              </template>
            </template>
          </template>
          <template v-else>
            <template v-if="tab === 'limits'">
              <p>مصرف مجموع پرداخت‌های قطعی و رزروهای باز در خرید فرگمنته. تغییر سقف، تعهد قبلی رو پاک نمی‌کنه.</p>
              <div v-for="k in periods" :key="k" class="detail">
                <span>{{ ceilings[k][0] }}</span>
                <b>مصرف <bdi>{{ ton(data.used[k]) }}</bdi> · باقی‌مونده <bdi>{{ ton(remainder(data.value[k], data.used[k])) }}</bdi></b>
              </div>
            </template>
            <p v-if="tab === 'circuit'" class="warning">مغایرت امنیتی، پرداخت رو همون لحظه متوقف می‌کنه. برای ازسرگیری به تایید دوباره مالک نیاز داریم.</p>
            <div class="fields">
              <label v-for="k in policyKeys" :key="k">{{ policyFields[k][0] }}
                <input class="field" :inputmode="scale(k) ? 'decimal' : 'numeric'" maxlength="30" dir="ltr" v-model="form[k]"
                  :aria-invalid="fieldError?.key === k" :aria-describedby="fieldError?.key === k ? 'sales-error' : undefined" @input="clear">
                <small v-if="fieldError?.key === k" id="sales-error" role="alert">{{ fieldError.message }}</small>
                <small>{{ policyFields[k][1] }}</small></label>
            </div>
          </template>
          <p class="hint mt-3">فقط {{ sections[current] }} ذخیره می‌شه. تغییرهای ثبت نشده بخش‌های دیگه تا وقتی این صفحه بازه نگه داشته می‌شن.</p>
          <div class="actions">
            <button class="btn" :disabled="blocked" @click="configure(current)">مرور {{ sections[current] }}</button>
            <button class="btn white" @click="resetSection">برگشت به نسخه ذخیره‌شده</button>
          </div>
        </section>
        <section v-else-if="tab === 'history'" class="panel">
          <p v-if="!previous.length">هنوز تغییری ثبت نشده.</p>
          <details v-for="entry in previous" :key="entry.revision" class="py-3">
            <summary>نسخه {{ number(entry.revision) }} · {{ entry.title }} · {{ stamp(entry.at) }}</summary>
            <div class="detail"><span>دلیل</span>{{ entry.reason }}</div>
            <div class="detail"><span>پرداخت</span>{{ entry.paused ? 'متوقف' : data.trial ? 'آزمایشی' : 'واقعی' }}</div>
            <div v-for="row in entry.rows" :key="row.label" class="detail"><span>{{ row.label }}</span>
              <b><bdi>{{ row.before }}</bdi> ← <bdi>{{ row.after }}</bdi></b></div>
            <div v-if="entry.revision !== data.revision" class="actions">
              <button v-for="k in entry.completed" :key="k" class="btn white" :disabled="blocked"
                @click="configure(k, entry.value)">مرور بازگردانی {{ sections[k] }}</button>
            </div>
          </details>
        </section>
        <section v-else-if="detail" class="panel">
          <div class="split flex-wrap"><h3>جزئیات سفارش</h3><button class="btn white" @click="overview(tab)">برگشت به فهرست</button></div>
          <template v-if="order">
            <div class="detail"><span>کد پیگیری</span><bdi class="select-all">{{ order.id }}</bdi></div>
            <div class="detail"><span>خدمت</span>{{ kinds[order.kind] }}</div>
            <div class="detail"><span>مقصد</span><bdi>{{ order.recipient === 'customer' ? 'گیرنده انتخابی مشتری' : order.recipient }}</bdi></div>
            <div class="detail"><span>{{ order.kind.endsWith('premium') ? 'مدت اشتراک' : 'مجموع استارز' }}</span>{{ payment(order) }}</div>
            <div v-if="order.winners" class="detail"><span>تعداد برندگان</span>{{ number(order.winners) }}</div>
            <div class="detail"><span>وضعیت</span>{{ order.needs_approval ? 'منتظر تایید مالک' : orderState(order) }}</div>
            <div class="detail"><span>آخرین نتیجه پیگیری</span>{{ lastOutcome(order) }}</div>
            <p v-if="order.completion === 'chain_and_accepted'" class="hint">سفارش طبق سیاست فروشگاه تکمیل شده. وصول به حساب گیرنده به‌طور مستقل مشاهده نشده.</p>
            <div class="detail"><span>زمان سفارش به وقت تهران</span>{{ stamp(order.at) }}</div>
            <div class="detail"><span>مبلغ سفارش مشتری</span>{{ toman(order.total) }}</div>
            <div class="detail"><span>اصل فاکتور فرگمنت</span><bdi>{{ ton(order.nano) }}</bdi></div>
            <div class="detail"><span>تخمین شبکه پیش از پرداخت</span><bdi>{{ ton(order.fee_estimate) }}</bdi></div>
            <template v-if="order.pricing">
              <h3 class="mt-5">مبنای پیش‌فاکتور · نسخه {{ number(order.revision!) }}</h3>
              <div class="detail"><span>منبع نرخ</span><bdi>{{ order.pricing.rate_source === 'sandbox' ? 'آزمایشی' : order.pricing.rate_source }}</bdi></div>
              <div v-if="Number(order.pricing.rate_at) > 0" class="detail"><span>زمان دریافت نرخ به وقت تهران</span>{{ stamp(new Date(Number(order.pricing.rate_at) * 1000).toISOString()) }}</div>
              <div v-if="order.pricing.rate_toman" class="detail"><span>نرخ روز</span><bdi>{{ rateLabel(order.pricing.rate_toman) }}</bdi></div>
              <div class="detail"><span>بهای موجودی با تخمین شبکه</span>{{ toman(order.pricing.book) }}</div>
              <div class="detail"><span>هزینه جایگزینی با تخمین شبکه</span>{{ toman(order.pricing.replacement) }}</div>
              <div class="detail"><span>هزینه مبنای قیمت</span>{{ toman(order.pricing.cost) }}</div>
            </template>
            <template v-if="order.needs_approval">
              <p class="warning">مبلغ از سقف خودکار بیشتره. تایید شما فقط برای همین سفارشه. سقف‌های قطعی دوباره بررسی می‌شن.</p>
              <div class="actions">
                <button class="btn" :disabled="blocked || data.paused" @click="decide(order,'approve')">تایید همین سفارش</button>
                <button class="btn white" :disabled="blocked" @click="decide(order,'reject')">رد پیش از ارسال</button>
              </div>
            </template>
            <template v-else-if="order.state === 'unknown' || order.state === 'reserved'">
              <p class="warning">تا روشن شدن نتیجه دوباره پرداخت نکنین و مبلغ رو برنگردونین.</p>
              <button class="btn mt-4" @click="sync('status')">بررسی مجدد وضعیت</button>
              <p class="hint mt-2">فقط وضعیت همین سفارش رو می‌پرسیم. پرداخت تازه‌ای انجام نمی‌شه.</p>
            </template>
            <template v-else-if="order.state === 'delivered' || order.state === 'failed' && order.fee !== null">
              <p v-if="order.winners && order.state === 'delivered'" class="success">بسته خریداری شد. مدیر کانال باید قرعه‌کشی رو در تلگرام شروع کنه.</p>
              <div v-if="order.state === 'delivered' && order.receipt" class="detail">
                <span>{{ order.recipient === 'customer' && order.completion !== 'independent_receipt' ? 'شناسه فنی تسویه' : 'شناسه فنی تحویل' }}</span><bdi class="select-all receipt" dir="ltr">{{ order.receipt }}</bdi>
              </div>
              <h3 class="mt-5">هزینه‌ها و سود نهایی</h3>
              <CostBreakdown v-if="order.breakdown" :parts="order.breakdown" />
              <div class="detail"><span>هزینه‌های جانبی داخل بهای تامین</span>{{ toman(order.extras) }}</div>
              <div class="detail"><span>جمع هزینه تامین</span>{{ toman(order.cost) }}</div>
              <div class="detail"><span>کارمزد داخلی و امضای محلی</span>صفر</div>
              <div class="detail"><span>شبکه بعد از برگشت‌ها</span><bdi>{{ ton(order.fee_units) }} · {{ toman(order.fee) }}</bdi></div>
              <template v-if="order.earnings">
                <div class="detail"><span>سود فروش</span>{{ toman(order.earnings.sale_profit) }}</div>
                <div class="detail"><span>تغییر ارزش موجودی</span>{{ toman(order.earnings.inventory_gain) }}</div>
              </template>
              <div class="detail"><span>سود نهایی</span><b>{{ toman(order.profit) }}</b></div>
              <p class="hint">تخمین و ذخیره احتیاطی شبکه رو به هزینه نهایی اضافه نمی‌کنیم. {{ data.trial ? "همه مبلغ‌ها آزمایشی‌ان." : "مبالغ دفتر واقعی" }}</p>
            </template>
          </template>
          <p v-else class="mt-4">سفارش پیدا نشد.</p>
        </section>
        <section v-else class="panel">
          <form class="flex gap-2 mb-4" @submit.prevent="inspect(query)">
            <input class="field" dir="ltr" v-model="query" maxlength="36" autocomplete="off" aria-label="کد پیگیری" placeholder="کد کامل سفارش">
            <button class="btn white">جستجو</button>
          </form>
          <p v-if="!visible.length">سفارشی در این فهرست نیست.</p>
          <article v-for="item in visible" :key="item.id" class="split flex-wrap border-t border-line py-3">
            <div><h3>{{ kinds[item.kind] }} · {{ payment(item) }}</h3>
              <small class="hint"><bdi>{{ item.id }}</bdi> · {{ stamp(item.at) }}</small></div>
            <div>{{ toman(item.total) }} · {{ item.needs_approval ? 'منتظر تایید' : orderState(item) }}</div>
            <button class="btn white" @click="inspect(item.id)">مشاهده جزئیات سفارش</button>
          </article>
        </section>
        <p v-if="error && !stale" role="alert" class="warning mt-4">{{ error }}</p>
      </fieldset>
    </template>
  </div>
</template>
<style scoped>
.urgent:not(:disabled) { background:#a73433 }
.urgent:not(:disabled):hover { background:#902823 }
.fields { display:grid; gap:16px; margin:16px 0; grid-template-columns:repeat(2,minmax(0,1fr)) }
.receipt { overflow-wrap:anywhere }
.fields input[aria-invalid=true] { border-color:#a73433 }
.fields #sales-error { color:#a73433; font-weight:600 }
.fields label { min-width:0 }
.fields small { display:block; font-weight:400; margin-top:5px; color:var(--color-muted) }
.sales :deep(.detail) { flex-wrap:wrap }
.sales :deep(.detail > *) { min-width:0 }
.sales .stats strong { font-size:17px }
.mobile-sales { display:none }
summary { cursor:pointer; color:var(--color-brand); font-weight:600 }
@media(max-width:760px) {
  .sales .field { font-size:16px; scroll-margin-block:90px }
  .fields,.sales .stats { grid-template-columns:minmax(0,1fr) }
  .sales .stats .panel div { width:100%; display:flex; justify-content:space-between; gap:10px; align-items:baseline; flex-wrap:wrap }
  .desktop-sales { display:none }
  .mobile-sales { display:block }
}
</style>
