<script setup lang="ts">
import { serviceLink } from './services'
import { computed, ref, shallowRef } from 'vue'
import { ArrowRight, ChevronLeft, CircleCheck, Clock3, FileClock, Plus, RefreshCw, Search } from '@lucide/vue'
import ReceiptReview from './ReceiptReview.vue'
import FinanceAction from './FinanceAction.vue'
import Pager from './Pager.vue'
import Services from './Services.vue'
import TonFinance from './TonFinance.vue'
import TonSupply from './TonSupply.vue'
import { gatewayStatus, latin, level, methodNames, rial, stamp, stateNames, validQuery, validUser, type Customer,
  type Deposit, type FinancialSummary, type Journal, type Reconciliation } from './business'
import { digits } from './model'
import { useListing } from './useListing'

const props = defineProps<{ section: 'customers' | 'finance'; csrf: string; owner: boolean; credit: boolean; servicesTrial?: boolean }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: []; identity: [uid: number] }>()
const tabs = { deposits: 'واریزها', journal: 'دفترکل', reconciliation: 'تطبیق موجودی' }
type Tab = keyof typeof tabs | 'customers'
type Row = Deposit | Customer | Journal | Reconciliation
type Detail = { mode: 'credit' | 'profile'; user?: Customer } | { mode: 'review'; deposit: Deposit }
const heading = {
  deposits: ['شناسه کاربر و واریز', 'مبلغ', 'روش شارژ', 'وضعیت'],
  journal: ['شناسه کاربر و واریز', 'مبلغ', 'روش شارژ', 'مانده پس از ثبت'],
  customers: ['شناسه کاربر', 'موجودی', 'سطح احراز', 'مانده سقف امروز'],
  reconciliation: ['شناسه کاربر', 'موجودی', 'جمع دفترکل', 'جمع واریزها'],
}
const users = props.section === 'customers'
const initialTon = props.owner && !users && location.hash === '#ton'
const initialServices = props.owner && props.servicesTrial && !users && serviceLink(location.hash)?.section === 'finance'
const extra = ref<'orders' | 'deposits' | 'supply' | 'services' | ''>(initialTon ? 'orders' : initialServices ? 'services' : '')
if (initialTon) history.replaceState(history.state, '', location.pathname + location.search)
const tab = ref<Tab>(users ? 'customers' : 'deposits')
const detail = shallowRef<Detail>()
const back = shallowRef<Detail>()
const returnTo = shallowRef<Detail>()
const stateFilter = ref(''), query = ref(''), filter = ref(''), success = ref('')
const permitsId = computed(() => tab.value === 'deposits' || tab.value === 'journal')
const valid = computed(() => !query.value.trim() || (permitsId.value ? validQuery(query.value) : validUser(query.value)))
const { loading, failure, data, page, retry, size } = useListing<Row, FinancialSummary>(() => {
  if (extra.value) return ''
  const params = new URLSearchParams({ q: filter.value })
  if (tab.value === 'deposits' && stateFilter.value) params.set('state', stateFilter.value)
  return tab.value + '?' + params
}, () => emit('unauthorized'))
const entries = computed(() => data.value?.items.map(row => 'state' in row && row.method === 'gateway'
  ? { ...row, gateway: gatewayStatus(row) } : row))
function search() {
  if (!valid.value) return
  filter.value = latin(query.value)
  retry.value++
}
function showJournal(uid: number) {
  returnTo.value = detail.value?.mode === 'profile' ? detail.value : undefined
  select('journal', String(uid))
}
function backToDetails() {
  detail.value = returnTo.value
  returnTo.value = undefined
}
function select(target: Tab, q = '') {
  extra.value = ''
  if (target !== 'journal') returnTo.value = undefined
  query.value = filter.value = q
  stateFilter.value = success.value = ''
  tab.value = target
  detail.value = back.value = undefined
}
function open(next: Detail) {
  success.value = ''
  back.value = detail.value
  detail.value = next
  window.scrollTo(0, 0)
}
function close(msg = '') {
  detail.value = msg ? undefined : back.value
  back.value = undefined
  success.value = msg
  if (!detail.value) retry.value++
  window.scrollTo(0, 0)
}
</script>

<template>
  <ReceiptReview v-if="detail?.mode === 'review'" :record="detail.deposit" :owner="owner" :csrf="csrf"
    v-model:pending="pending" @close="close" @unauthorized="emit('unauthorized')" />
  <FinanceAction v-else-if="detail" :key="detail.mode" :owner="owner" v-bind="detail" :csrf="csrf" v-model:pending="pending"
    @close="close" @unauthorized="emit('unauthorized')" @credit="open({ mode: 'credit', user: $event })"
    @journal="showJournal" @identity="emit('identity', $event)" />
  <template v-else>
    <div v-if="success" class="success mb-5" role="status"><CircleCheck /><div>{{ success }}</div></div>
    <header class="split mb-5 flex-wrap">
      <div>
        <h1>{{ users && tab === 'customers' ? 'کاربران' : 'امور مالی' }}</h1>
        <p v-if="extra === 'supply'">عددهای رسید خرید رو وارد کنین و قبل از ثبت، جمع هزینه رو بررسی کنین.</p>
        <p v-else-if="extra" class="hidden md:block">برای دیدن رسید و وضعیت، روی جزئیات بزنین.</p>
        <p v-else-if="!users" class="hidden md:block">واریزها را بررسی کنید و تغییرات کیف پول را ببینید.</p>
      </div>
      <button v-if="returnTo" class="btn white" @click="backToDetails"><ArrowRight />بازگشت</button>
      <button v-else-if="users && tab !== 'customers'" class="btn white" @click="select('customers')"><ArrowRight />بازگشت به کاربران</button>
      <button v-else-if="!extra && tab === 'deposits' && credit" class="btn" :disabled="pending" @click="open({ mode: 'credit' })"><Plus />شارژ دستی</button>
    </header>
    <slot v-if="users && tab === 'customers'" />
    <div v-if="!users && owner" class="subnav">
      <button v-for="(label, key) in tabs" :key="key" :aria-current="!extra && tab === key ? 'page' : undefined"
        :disabled="pending" @click="select(key)">{{ label }}</button>
      <button :disabled="pending" :aria-current="extra === 'orders' ? 'page' : undefined" @click="extra = 'orders'">سفارش‌های TON</button>
      <button :disabled="pending" :aria-current="extra === 'deposits' ? 'page' : undefined" @click="extra = 'deposits'">واریزهای TON</button>
      <button :disabled="pending" :aria-current="extra === 'supply' ? 'page' : undefined" @click="extra = 'supply'">ثبت تامین TON</button>
      <button v-if="servicesTrial" :disabled="pending" :aria-current="extra === 'services' ? 'page' : undefined" @click="extra = 'services'">خدمات تلگرام</button>
    </div>
    <Services v-if="owner && servicesTrial && extra === 'services'" finance :csrf="csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
    <TonSupply v-else-if="owner && extra === 'supply'" :csrf="csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
    <TonFinance v-else-if="owner && extra && extra !== 'supply' && extra !== 'services'" :key="extra" :type="extra" :csrf="csrf"
      v-model:pending="pending" @unauthorized="emit('unauthorized')" />
    <template v-else>
    <div v-if="owner && tab === 'deposits' && data?.summary" class="stats">
      <div class="panel"><div class="icon peach"><Clock3 /></div><div><small>در انتظار بررسی</small>
        <strong>{{ digits(data.summary.review) }}</strong> رسید</div></div>
      <div class="panel"><div class="icon"><FileClock /></div><div><small>نتیجه نامشخص</small>
        <strong>{{ digits(data.summary.unknown) }}</strong> واریز</div></div>
      <div class="panel"><div class="icon"><CircleCheck /></div><div><small>تایید شده امروز</small>
        <strong>{{ data.summary.credited_today.toLocaleString('fa-IR') }}</strong> تومان</div></div>
    </div>
    <section class="panel">
      <div class="split pb-4 border-b border-line flex-wrap">
        <h2>{{ tab === 'customers' ? 'فهرست کاربران' : tabs[tab] }}</h2>
        <span class="pill neutral">{{ entries?.some(row => 'gateway' in row) ? 'مبلغ درخواست به تومان' : 'مبالغ به تومان' }}</span>
      </div>
      <div class="split flex-wrap mt-4">
        <form class="flex gap-2 grow max-w-md" @submit.prevent="search">
          <input v-model="query" type="search" class="field text-sm" maxlength="64" :aria-invalid="!valid"
            aria-label="جست‌وجو" :placeholder="permitsId ? 'شناسه کاربر یا واریز' : 'شناسه کاربر'" />
          <button type="submit" class="btn white px-3" aria-label="جست‌وجو" :disabled="!valid || loading"><Search /></button>
        </form>
        <div class="flex gap-2">
          <select v-if="tab === 'deposits'" v-model="stateFilter" class="field text-sm" aria-label="وضعیت واریز">
            <option value="">همه وضعیت‌ها</option>
            <option value="issue">در انتظار پیگیری</option>
            <option v-for="(label, key) in stateNames" :key="key" :value="key">{{ label }}</option>
          </select>
          <button class="btn white px-3" :disabled="loading" @click="retry++" aria-label="دریافت دوباره"><RefreshCw /></button>
        </div>
      </div>
      <p v-if="!valid" class="invalid mt-2">شناسه معتبر وارد کنید.</p>
      <p v-if="filter" class="mt-3 text-sm">نتایج برای <bdi>{{ filter }}</bdi>
        <button class="text-brand mr-2" @click="query = filter = ''">حذف جست‌وجو</button></p>
      <p v-if="loading" class="py-6" role="status">دریافت اطلاعات…</p>
      <div v-else-if="failure" class="mt-5">
        <p class="warning" role="alert">{{ failure }}</p>
        <button class="btn white mt-3" @click="retry++">تلاش دوباره</button>
      </div>
      <template v-else-if="data?.items.length">
        <div class="entry headings mt-5"><span v-for="label in heading[tab]" :key="label">{{ label }}</span></div>
        <article v-for="row in entries" :key="'id' in row ? row.id : row.user_id" class="entry">
          <div>
            <bdi class="select-all font-semibold">{{ row.user_id }}</bdi>
            <small v-if="'deposit_id' in row || 'state' in row" class="block text-muted select-all">
              <bdi>{{ 'deposit_id' in row ? row.deposit_id : row.id }}</bdi>
            </small>
          </div>
          <div><small>{{ heading[tab][1] }}</small>
            <bdi>{{ ('amount' in row ? row.amount : row.balance).toLocaleString('fa-IR') }}</bdi>
            <template v-if="'gateway' in row">
              تومان
              <span class="block text-xs text-muted">مبلغ درگاه {{ rial(row.expected_rial) }}</span>
              <span class="block text-xs text-muted">دریافتی {{ rial(row.received_rial) }}</span>
            </template>
          </div>
          <template v-if="'method' in row">
            <div>{{ methodNames[row.method] }}
              <span v-if="'sandbox' in row && row.sandbox" class="pill neutral">آزمایشی</span>
              <span class="block text-xs text-muted">{{ stamp('at' in row ? row.at : row.created_at) }}</span>
            </div>
            <div v-if="'gateway' in row" class="gateway">
              <span class="pill" :class="row.gateway.style">{{ row.gateway.label }}</span>
              <span class="block text-xs text-muted mt-1">{{ row.gateway.hint }}</span>
            </div>
            <template v-else-if="'state' in row">
              <span v-if="row.issue" class="pill review">در انتظار پیگیری</span>
              <span v-else class="pill" :class="row.state">{{ stateNames[row.state] }}</span>
              <button class="btn" :class="{ white: row.state !== 'review' }"
                @click="open({ mode: 'review', deposit: row })">
                {{ row.issue ? 'پیگیری' : row.state === 'review' ? 'بررسی' : 'مشاهده' }}<ChevronLeft />
              </button>
            </template>
            <template v-else>
              <div><small>مانده پس از ثبت</small>{{ row.balance_after.toLocaleString('fa-IR') }}</div>
              <span class="hint">سند {{ digits(row.id) }}</span>
            </template>
          </template>
          <template v-else-if="'verified_at' in row">
            <span class="pill" :class="{ neutral: !row.verified_at }">{{ level(row) }}</span>
            <div><small>مانده سقف امروز</small>{{ row.remaining.toLocaleString('fa-IR') }}</div>
            <button class="btn white" @click="open({ mode: 'profile', user: row })">مشاهده<ChevronLeft /></button>
          </template>
          <template v-else>
            <div><small>جمع دفترکل</small>{{ row.journal_total.toLocaleString('fa-IR') }}</div>
            <div><small>جمع واریزها</small>{{ row.settled_total.toLocaleString('fa-IR') }}</div>
            <button class="pill" :class="{ rejected: !row.matches }" @click="select('journal', String(row.user_id))">
              {{ row.matches ? 'مطابق' : 'مغایرت' }}<ChevronLeft />
            </button>
          </template>
        </article>
        <Pager v-model="page" :total="data.total" :size="size" />
      </template>
      <p v-else class="mt-6">موردی پیدا نشد.</p>
    </section>
    </template>
  </template>
</template>

<style scoped>
.entry { display: grid; grid-template-columns: minmax(0,1.5fr) 1fr 1.15fr 1.1fr 100px; gap: 12px; align-items: center;
  font-size: 14px; padding: 14px 12px; border-bottom: 1px solid var(--color-line); }
.entry > * { min-width: 0; }
.entry .btn { padding-inline: 8px; min-height: 38px; font-size: 13px; }
.entry div:not(:first-child) small { display: none; }
.headings { background: #f5f8f6; padding-block: 10px; font-size: 13px; color: var(--color-muted); border: none; border-radius: 9px; }
.entry .pill { justify-self: start; padding: 5px 9px; }
.gateway { grid-column: 4 / -1; }
.review { background: #ffefd7; color: #874914; }
.unknown, .open, .sending, .expired { background: #eff3f1; color: var(--color-muted); }
.rejected { background: #ffebe7; color: #a63427; }
@media(max-width: 1150px) {
  .entry { gap: 7px; grid-template-columns: minmax(0,1fr) .8fr 1fr 1fr 88px; padding-inline: 5px; }
}
@media(max-width: 820px), (min-width: 971px) and (max-width: 1050px) {
  .entry { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 12px; }
  .headings { display: none; }
  .entry div:not(:first-child) small { display: block; font-size: 12px; color: var(--color-muted); }
  .entry .btn { justify-self: start; }
  .gateway { grid-column: auto; }
}
</style>
