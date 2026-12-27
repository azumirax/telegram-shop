<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { CircleStop, RefreshCw, ShieldCheck } from '@lucide/vue'
import { ApiError, request } from './api'
import { latin, stamp } from './business'
import { number, stages } from './services'
import { failureText, toman } from './ton'
import CostBreakdown from './CostBreakdown.vue'
import { conversion, supplyTotal } from './tonOperations'
import SalesApproval from './SalesApproval.vue'
import { actions, ceilings, changes, circuit, draft, keys, kinds, parseSupply, payment, periods, policyFields,
  pricing, products, remainder, salesLink, supplyFields, supplyMethod, supplyRows, tolerance, ton, unit, validate,
  type Change, type Kind, type Order, type Policy, type ReviewRow, type SalesReport, type Supply } from './sales'

const props = defineProps<{ csrf: string }>()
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
const selected = ref<Kind>('stars'), query = ref(''), stopping = ref(false)
const error = ref(''), success = ref(''), stale = ref(false), checked = ref('')
const review = shallowRef<{ change: Change; rows: ReviewRow[] }>()
const product = computed(() => form.value!.products[selected.value])
const reasons: Record<string, string> = {
  unconfigured: 'هنوز محدودیت‌ها تنظیم نشدن.', manual: 'توقف دستی مالک', security: 'مغایرت امنیتی',
  failures: 'خطاهای مالی پیاپی', '': 'بدون توقف',
}
const outcomes: Record<string, string> = {
  wait: 'منتظر تایید شماست', limit: 'به سقف مجاز نزدیک شدیم', approved: 'مالک تایید کرده', declined: 'مالک رد کرده',
  unknown: 'نتیجه قطعی نرسیده', transfer: 'پرداخت ثبت شده و منتظر تایید تحویلیم', failures: 'پرداخت یا تحویل با خطا روبرو شده',
  security: 'اطلاعات پرداخت با سفارش یکی نیست', delivered: 'تحویل تایید شده', rejected: 'تحویل رد شده',
  expired: 'مهلت سفارش تموم شده', price: 'هزینه سفارش تغییر کرده', paused: 'پرداخت تازه متوقفه', unavailable: 'خدمت در دسترس نیست',
}
const configured = computed(() => !!data.value && data.value.value.order_nano !== '0')
const reason = computed(() => data.value?.cause === 'unconfigured' && configured.value
  ? 'تنظیمات آماده‌ست و منتظر تایید شروع آزمایشی هستیم.'
  : reasons[data.value?.cause ?? ''] ?? 'پرداخت نیاز به بررسی داره.')
const policyKeys = computed(() => tab.value === 'limits' ? keys(ceilings) : tab.value === 'drift' ? keys(tolerance) :
  tab.value === 'circuit' ? keys(circuit) : [])
const fixed = ref<Record<Kind, boolean>>({ stars: false, premium: false, giveaway_stars: false, giveaway_premium: false })
const supply = ref<Supply>(emptySupply())
const supplyKeys = computed(() => keys(supplyFields).filter(k => supply.value.method === 'usdt' ||
  !conversion(k)))
const rows = computed(() => data.value?.orders ?? [])
const approvals = computed(() => rows.value.filter(o => o.needs_approval))
const needsReview = computed(() => rows.value.filter(o => o.state === 'unknown' || o.state === 'reserved' && !o.needs_approval))
const visible = computed(() => tab.value === 'approvals' ? approvals.value : tab.value === 'follow' ? needsReview.value : rows.value)
const order = computed(() => rows.value.find(o => o.id === detail.value))
const available = computed(() => data.value ? ton(remainder(data.value.stock.nano, data.value.stock.held)) : '—')
const previous = computed(() => data.value?.history.map((change, i, rows) => ({
  ...change, title: actions[change.action as keyof typeof actions] ?? reasons[change.action] ?? 'تغییر وضعیت',
  rows: rows[i + 1] ? changes(rows[i + 1].value, change.value) : [],
})) ?? [])
let active: AbortController | undefined

function emptySupply(): Supply {
  return { method: 'ton', source: '', nano: '', purchase_toman: '', trade_toman: '0', withdrawal_toman: '0',
    conversion_toman: '0', other_toman: '0', reference_toman: '', usdt_micro: '' }
}
function clear() { error.value = success.value = '' }
function overview(target: Tab) {
  if (pending.value || review.value) return
  clear()
  if (detail.value) {
    detail.value = query.value = ''
    void sync()
  }
  tab.value = target
}
function populate(v: Policy) {
  form.value = draft(v)
  for (const k of products) fixed.value[k] = v.products[k].markup_toman !== '0'
}
function accept(next: SalesReport, msg = '') {
  if (next.trial !== true || next.connected !== false) {
    data.value = undefined
    error.value = 'وضعیت آزمایشی تایید نشد.'
    return
  }
  data.value = next
  populate(next.value)
  supply.value = emptySupply()
  review.value = undefined
  checked.value = stamp(new Date().toISOString())
  stale.value = false
  success.value = msg
}
function complete(next: SalesReport) {
  clear()
  tab.value = 'overview'
  detail.value = query.value = ''
  accept(next, 'تغییر آزمایشی ثبت شد.')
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
      method === 'status' ? 'وضعیت همین سفارش بررسی شد. پرداختی انجام نشد.' : '')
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
onBeforeUnmount(() => active?.abort())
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
  if (pending.value || stale.value || review.value || !data.value) return
  clear()
  if (!rows.length) { error.value = 'چیزی تغییر نکرده.'; return }
  review.value = { change: { action, confirmed: true, reason: '', revision: data.value.revision, ...extra }, rows }
  window.scrollTo(0, 0)
}
function configure(value?: Policy) {
  try {
    const next = validate(value ? draft(value) : form.value!)
    confirm('configure', changes(data.value!.value, next), { value: next })
  } catch (e) { error.value = (e as Error).message }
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
    ? 'رفع توقف پرداخت‌های آزمایشی فرگمنت و ارسال تون در محدوده تنظیمات هر خدمت'
    : 'رفع توقف ارسال تون طبق تنظیمات قبلی · خرید فرگمنت تا تنظیم محدودیت‌ها بسته می‌مونه' }])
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
      <div><h1>مدیریت فروش</h1><p>خرید مستقیم از فرگمنت با تون · فقط آزمایش مالک</p></div>
      <div class="flex flex-wrap gap-2">
        <button class="btn white" v-if="!review" :disabled="pending" @click="emit('device')"><ShieldCheck />امنیت حساب</button>
        <button class="btn urgent" :disabled="stopping" @click="sync('stop')"><CircleStop />توقف فوری پرداخت‌ها</button>
      </div>
    </header>
    <div v-if="error && (!data || stale)" class="warning mb-4" role="alert">{{ error }}
      <button class="underline" :disabled="pending" @click="sync()">گرفتن وضعیت تازه</button></div>
    <p v-if="success" class="success mb-4" role="status">{{ success }}</p>
    <p v-if="!data && !error" role="status">داریم اطلاعات فروش رو می‌گیریم…</p>
    <SalesApproval v-if="review" :change="review.change" :rows="review.rows" :csrf="csrf"
      v-model:pending="pending" @cancel="review = undefined" @reload="sync()" @saved="complete"
      @unauthorized="emit('unauthorized')" />
    <template v-else-if="data && form && !stale">
      <div v-if="data.paused" class="warning mb-4 split flex-wrap">
        <span>پرداخت تازه فرگمنت متوقفه · {{ reason }} پیگیری‌های قبلی ادامه دارن.
          <template v-if="data.cause !== 'unconfigured'">ارسال تازه تون هم متوقفه.</template>
          <template v-if="!configured && data.cause === 'manual'">ازسرگیری فعلا فقط روی ارسال تون اثر داره.</template>
          <template v-else-if="!configured">برای شروع خرید فرگمنت، اول محدودیت‌ها و توقف خودکار رو تنظیم کنین.</template>
        </span>
        <button class="btn white" :disabled="pending || (!configured && data.cause !== 'manual')" @click="resume">ازسرگیری پرداخت‌ها</button>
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
          <span class="pill neutral">نسخه {{ number(data.revision) }} · آزمایشی</span></div>
        <div v-if="tab === 'overview' || tab === 'wallet'" class="stats">
          <div class="panel"><div><small>موجودی کیف خرید</small><strong><bdi>{{ ton(data.stock.nano) }}</bdi></strong></div></div>
          <div class="panel"><div><small>تعهد سفارش‌های باز</small><strong><bdi>{{ ton(data.stock.held) }}</bdi></strong></div></div>
          <div class="panel"><div><small>قابل خرج</small><strong><bdi>{{ available }}</bdi></strong></div></div>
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
            <div class="detail"><span>اتصال بیرونی</span>قطع · شبیه‌سازی</div>
            <div v-for="(name,k) in kinds" :key="k" class="detail">
              <span>{{ name }}</span>{{ data.value.products[k].enabled ? 'روشن در آزمایش' : 'خاموش' }}</div>
            <div class="actions">
              <button class="btn white" @click="overview('products')">تنظیم قیمت فروش</button>
              <button class="btn white" @click="overview('limits')">تنظیم سقف‌ها</button>
            </div>
          </section>
        </div>
        <section v-else-if="tab === 'connection'" class="panel">
          <h3>مسیر مستقیم فرگمنت</h3>
          <div class="detail"><span>وضعیت اتصال بیرونی</span>غیرفعال</div>
          <div class="detail"><span>آخرین بررسی پنل به وقت تهران</span>{{ checked }}</div>
          <div class="detail"><span>آخرین پاسخ واقعی فرگمنت</span>ثبت نشده</div>
          <p class="warning mt-4">فقط وضعیت محلی رو می‌خونیم. دسترسی خرید واقعی تایید نشده. اطلاعات ورود یا کیف پول وارد نکنین.</p>
          <button class="btn mt-5" @click="sync()"><RefreshCw />بررسی وضعیت</button>
        </section>
        <template v-else-if="tab === 'wallet'">
          <section class="panel">
            <h3>ثبت تامین عمده آزمایشی</h3>
            <p>فقط سابقه تهیه موجودی رو ثبت می‌کنین. هیچ انتقال، تبدیل یا خرید واقعی انجام نمی‌شه. اینجا فقط موجودی آزمایشی خرید فرگمنت رو می‌بینین.</p>
            <div class="detail"><span>ارزش دفتری موجودی</span>{{ toman(data.stock.cost) }}</div>
            <div class="fields">
              <label>روش تهیه<select class="field" v-model="supply.method">
                <option value="ton">خرید مستقیم تون</option><option value="usdt">خرید تتر و تبدیل به تون</option></select></label>
              <label>شناسه یکتای تامین<input class="field" v-model="supply.source" maxlength="64" dir="ltr" autocomplete="off">
                <small>از شناسه ساختگی استفاده کنین. اطلاعات خصوصی ننویسین.</small></label>
              <label v-for="k in supplyKeys" :key="k">{{ supplyFields[k][0] }} {{ k.endsWith('_toman') ? '(تومان)' : '' }}
                <input class="field" inputmode="decimal" maxlength="30" dir="ltr" v-model="supply[k]"><small>{{ supplyFields[k][1] }}</small></label>
            </div>
            <p class="hint">اختلاف با نرخ مرجع فقط برای گزارشه. هزینه‌ای که در مبلغ اصلی هست رو دوباره ثبت نکنین.</p>
            <div v-if="data.stock.held !== '0'" class="warning mt-4">تا وقتی موجودی رزرو شده، ثبت تامین بسته‌ست.
              <button class="underline" @click="sync()">گرفتن وضعیت تازه</button></div>
            <button v-else class="btn mt-4" @click="addSupply">مرور تامین</button>
          </section>
          <section class="panel mt-4">
            <h3>سابقه تهیه موجودی</h3>
            <p v-if="!data.supplies.length">هنوز تامین آزمایشی ثبت نشده.</p>
            <details v-for="item in data.supplies" :key="item.source" class="py-3">
              <summary>{{ supplyMethod(item.method) }} · {{ stamp(item.at) }} · <bdi>{{ ton(item.nano) }}</bdi></summary>
              <div v-for="[name, value] in supplyRows(item)" :key="name" class="detail"><span>{{ name }}</span><bdi>{{ value }}</bdi></div>
              <div class="detail"><span>دلیل</span>{{ item.reason }}</div>
            </details>
          </section>
        </template>
        <section v-else-if="tab === 'products' || policyKeys.length" class="panel">
          <p v-if="!configured" class="warning mb-4">هنوز تنظیمی ثبت نشده. حدها و توقف خودکار رو تنظیم کنین. صفر به معنی نامحدود نیست.</p>
          <template v-if="tab === 'products'">
            <div class="fields">
              <label>خدمت<select class="field" v-model="selected">
                <option v-for="(name,k) in kinds" :key="k" :value="k">{{ name }}</option></select></label>
              <label>فروش آزمایشی<select class="field" v-model="product.enabled">
                <option :value="false">خاموش</option><option :value="true">روشن</option></select>
                <small>توقف فروش روی پیگیری سفارش‌های باز اثر نداره.</small></label>
            </div>
            <p v-if="selected.startsWith('giveaway')" class="warning">خرید فقط برای بسته‌ست. شروع قرعه‌کشی در تلگرام با مدیر کاناله.
              محدودیت اینجا برای تعداد برنده‌هاست. ترکیب بسته هم باید تایید بشه.
              <template v-if="selected === 'giveaway_stars'">در آزمایش برای هر برنده حداقل ۱۰۰ استارز و حداکثر ۱۰٬۰۰۰ برنده برای کل بسته در نظر می‌گیریم.</template>
              <template v-else>در آزمایش برای دوره‌های ۳، ۶ و ۱۲ ماهه تا ۲۴٬۰۰۰ برنده قابل انتخابه.</template>
            </p>
            <p v-else-if="selected === 'premium'">فقط اشتراک ۳، ۶ و ۱۲ ماهه در بازه انتخابی بررسی می‌شه.</p>
            <p v-else>بازه آزمایشی از ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ استارزه.</p>
            <div class="fields">
              <label>روش تعیین سود<select class="field" v-model="fixed[selected]" @change="product.markup_bps = product.markup_toman = '0'">
                <option :value="false">درصدی</option><option :value="true">مبلغ ثابت هر سفارش</option></select></label>
              <template v-for="(field,k) in pricing" :key="k">
                <label v-if="k !== (fixed[selected] ? 'markup_bps' : 'markup_toman')">{{ field[0] }} {{ k.endsWith('_units') ? '(' + unit(selected) + ')' : '' }}
                  <input class="field" inputmode="decimal" maxlength="22" dir="ltr" v-model="product[k]"><small>{{ field[1] }}</small></label>
              </template>
            </div>
            <p class="hint">فاصله دریافت نرخ نمایشی تتر از تنظیمات خرید تون قابل تغییره. نرخ نمایشی جای هزینه واقعی تهیه رو نمی‌گیره.</p>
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
                <input class="field" inputmode="decimal" maxlength="30" dir="ltr" v-model="form[k]">
                <small>{{ policyFields[k][1] }}</small></label>
            </div>
          </template>
          <p class="hint mt-3">همه تغییرهای قیمت، محدودیت، اختلاف قیمت و توقف خودکار با هم مرور و تایید می‌شن.</p>
          <div class="actions">
            <button class="btn" @click="configure()">مرور تغییرها</button>
            <button class="btn white" @click="populate(data.value); clear()">برگشت به نسخه ذخیره‌شده</button>
          </div>
        </section>
        <section v-else-if="tab === 'history'" class="panel">
          <p v-if="!previous.length">هنوز تغییری ثبت نشده.</p>
          <details v-for="entry in previous" :key="entry.revision" class="py-3">
            <summary>نسخه {{ number(entry.revision) }} · {{ entry.title }} · {{ stamp(entry.at) }}</summary>
            <div class="detail"><span>دلیل</span>{{ entry.reason }}</div>
            <div class="detail"><span>پرداخت</span>{{ entry.paused ? 'متوقف' : 'آزمایشی' }}</div>
            <div v-for="row in entry.rows" :key="row.label" class="detail"><span>{{ row.label }}</span>
              <b><bdi>{{ row.before }}</bdi> ← <bdi>{{ row.after }}</bdi></b></div>
            <button v-if="entry.revision !== data.revision && entry.value.order_nano !== '0'" class="btn white mt-4" @click="configure(entry.value)">مرور بازگردانی تنظیمات</button>
          </details>
        </section>
        <section v-else-if="detail" class="panel">
          <div class="split flex-wrap"><h3>جزئیات سفارش</h3><button class="btn white" @click="overview(tab)">برگشت به فهرست</button></div>
          <template v-if="order">
            <div class="detail"><span>کد پیگیری</span><bdi class="select-all">{{ order.id }}</bdi></div>
            <div class="detail"><span>خدمت</span>{{ kinds[order.kind] }}</div>
            <div class="detail"><span>مقصد نمونه</span><bdi>{{ order.recipient }}</bdi></div>
            <div class="detail"><span>{{ order.kind.endsWith('premium') ? 'مدت اشتراک' : 'مجموع استارز' }}</span>{{ payment(order) }}</div>
            <div v-if="order.winners" class="detail"><span>تعداد برندگان</span>{{ number(order.winners) }}</div>
            <div class="detail"><span>وضعیت</span>{{ order.needs_approval ? 'منتظر تایید مالک' : stages[order.state] }}</div>
            <div class="detail"><span>آخرین نتیجه پیگیری</span>{{ outcomes[order.reason] ?? 'هنوز نتیجه‌ای ثبت نشده' }}</div>
            <div class="detail"><span>زمان سفارش به وقت تهران</span>{{ stamp(order.at) }}</div>
            <div class="detail"><span>مبلغ سفارش مشتری</span>{{ toman(order.total) }}</div>
            <div class="detail"><span>اصل فاکتور فرگمنت</span><bdi>{{ ton(order.nano) }}</bdi></div>
            <div class="detail"><span>تخمین شبکه پیش از پرداخت</span><bdi>{{ ton(order.fee_estimate) }}</bdi></div>
            <template v-if="order.needs_approval">
              <p class="warning">مبلغ از سقف خودکار بیشتره. تایید شما فقط برای همین سفارشه. سقف‌های قطعی دوباره بررسی می‌شن.</p>
              <div class="actions">
                <button class="btn" :disabled="data.paused" @click="decide(order,'approve')">تایید همین سفارش</button>
                <button class="btn white" @click="decide(order,'reject')">رد پیش از ارسال</button>
              </div>
            </template>
            <template v-else-if="order.state === 'unknown' || order.state === 'reserved'">
              <p class="warning">{{ order.state === 'unknown' ? 'هنوز مدرک قطعی تحویل نداریم.' : 'مبلغ و موجودی رزرو شدن.' }}
                انتقال به تنهایی رسید خرید نیست. دوباره پرداخت نکنین و رزرو رو برنگردونین.</p>
              <button class="btn mt-4" @click="sync('status')">بررسی مجدد وضعیت</button>
              <p class="hint mt-2">فقط وضعیت همین سفارش رو می‌پرسیم. پرداخت تازه‌ای انجام نمی‌شه.</p>
            </template>
            <template v-else-if="order.state === 'delivered' || order.state === 'failed' && order.fee !== null">
              <p v-if="order.winners && order.state === 'delivered'" class="success">بسته خریداری شد. مدیر کانال باید قرعه‌کشی رو در تلگرام شروع کنه.</p>
              <h3 class="mt-5">هزینه‌ها و سود نهایی</h3>
              <CostBreakdown v-if="order.breakdown" :parts="order.breakdown" />
              <div class="detail"><span>هزینه‌های جانبی داخل بهای تامین</span>{{ toman(order.extras) }}</div>
              <div class="detail"><span>جمع هزینه تامین</span>{{ toman(order.cost) }}</div>
              <div class="detail"><span>کارمزد داخلی و امضای محلی</span>صفر</div>
              <div class="detail"><span>شبکه بعد از برگشت‌ها</span><bdi>{{ ton(order.fee_units) }} · {{ toman(order.fee) }}</bdi></div>
              <div class="detail"><span>سود نهایی</span><b>{{ toman(order.profit) }}</b></div>
              <p class="hint">تخمین و ذخیره احتیاطی شبکه رو به هزینه نهایی اضافه نمی‌کنیم. همه مبلغ‌ها آزمایشی‌ان.</p>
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
            <div>{{ toman(item.total) }} · {{ item.needs_approval ? 'منتظر تایید' : stages[item.state] }}</div>
            <button class="btn white" @click="inspect(item.id)">مشاهده جزئیات سفارش</button>
          </article>
        </section>
        <p v-if="error" role="alert" class="warning mt-4">{{ error }}</p>
      </fieldset>
    </template>
  </div>
</template>
<style scoped>
.urgent:not(:disabled) { background:#a73433 }
.urgent:not(:disabled):hover { background:#902823 }
.fields { display:grid; gap:16px; margin:16px 0; grid-template-columns:repeat(2,minmax(0,1fr)) }
.fields label { min-width:0 }
.fields small { display:block; font-weight:400; margin-top:5px; color:var(--color-muted) }
.sales :deep(.detail) { flex-wrap:wrap }
.sales :deep(.detail > *) { min-width:0 }
.sales .stats strong { font-size:17px }
.mobile-sales { display:none }
summary { cursor:pointer; color:var(--color-brand); font-weight:600 }
@media(max-width:760px) {
  .fields,.sales .stats { grid-template-columns:minmax(0,1fr) }
  .sales .stats .panel div { width:100%; display:flex; justify-content:space-between; gap:10px; align-items:baseline; flex-wrap:wrap }
  .desktop-sales { display:none }
  .mobile-sales { display:block }
}
</style>
