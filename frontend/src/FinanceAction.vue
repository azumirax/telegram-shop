<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { ArrowRight, BookOpen, Check, FileCheck2, Plus, Search } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import ReasonField from './ReasonField.vue'
import { ApiError, errorMessage, request } from './api'
import { amount, latin, level, money, operationError, stamp,
  uncertain, validTransfer, validUser, type Customer, type CreditInfo, type Page } from './business'
import { validReason } from './model'

const props = defineProps<{
  csrf: string; mode: 'credit' | 'profile'; user?: Customer; standalone?: boolean; owner?: boolean
}>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{
  unauthorized: []; close: [message?: string]; journal: [uid: number]; credit: [user: Customer]; identity: [uid: number]
}>()
const labels = { credit: 'شارژ دستی', profile: 'حساب کاربر' }
const modal = ref<InstanceType<typeof Confirmation>>()
const customer = shallowRef<Customer>()
const info = shallowRef<CreditInfo>()
const transfer = ref(''), raw = ref(''), uid = ref(''), reason = ref('')
const locked = ref(false)
const failure = ref(''), loading = ref(false)
const manual = props.mode === 'credit', profile = props.mode === 'profile'
const value = computed(() => amount(raw.value))
const bank = computed(() => latin(transfer.value).toUpperCase())
const issue = computed(() => {
  if (!manual || !customer.value || !info.value) return ''
  const rules = info.value
  if (!rules.enabled) return 'شارژ دستی در تنظیمات غیرفعال است.'
  if (!customer.value.verified_at && !customer.value.trial) return 'شماره این کاربر هنوز تایید نشده است.'
  if (!customer.value.remaining) return 'امروز امکان شارژ این حساب وجود ندارد.'
  const n = value.value
  if (n === null) return ''
  if (!Number.isSafeInteger(n)) return 'مبلغ را به تومان و با عدد صحیح مثبت وارد کنید.'
  if (n > customer.value.remaining) return 'مبلغ از مانده سقف امروز بیشتر است.'
  if (rules.minimum && n < rules.minimum) return 'حداقل شارژ ' + money(rules.minimum) + ' است.'
  if (rules.maximum && n > rules.maximum) return 'حداکثر شارژ ' + money(rules.maximum) + ' است.'
  return ''
})
const ready = computed(() => manual && !!info.value && !!customer.value && !pending.value && !loading.value
  && !locked.value && validReason(reason.value) && !!value.value && !issue.value && validTransfer(bank.value))
const id = manual ? crypto.randomUUID() : undefined
const controller = new AbortController()
onUnmounted(() => controller.abort())
async function load() {
  const target = props.user?.user_id ?? Number(latin(uid.value))
  if (loading.value || !validUser(String(target))) return
  loading.value = true
  failure.value = ''
  try {
    if (manual) {
      info.value = await request<CreditInfo>('credit-info?user_id=' + target, undefined, undefined, controller.signal)
      customer.value = info.value.customer?.user_id === target ? info.value.customer : undefined
    } else {
      const result = await request<Page<Customer>>('customers?q=' + target, undefined, undefined, controller.signal)
      customer.value = result.items.find(c => c.user_id === target)
    }
    if (!customer.value) failure.value = 'کاربری با این شناسه پیدا نشد.'
  } catch (error) {
    if (controller.signal.aborted) return
    failure.value = error instanceof ApiError && error.status === 404 ? 'کاربری با این شناسه پیدا نشد.' : errorMessage(error)
    if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
  } finally { loading.value = false }
}
onMounted(() => { if (props.user) void load() })
async function submit() {
  if (!ready.value || !customer.value) return
  const body = { user_id: customer.value.user_id, reason: reason.value.trim(), confirmed: true,
    id, amount: value.value, transfer: bank.value, sales_revision: info.value?.sales_revision }
  pending.value = true
  failure.value = ''
  let denied = false
  try {
    const result = await request<{ state: string }>('credit', body, props.csrf)
    if (result.state !== 'settled') throw new Error('Unconfirmed')
    locked.value = true
    emit('close', (customer.value.trial ? 'واریز آزمایشی ' : 'واریز ') + money(value.value) + ' تایید شد. شناسه پیگیری ' + id)
  } catch (error) {
    failure.value = operationError(error)
    locked.value = uncertain(error) || error instanceof ApiError && error.status === 409
    denied = error instanceof ApiError && [401, 403].includes(error.status)
  } finally { pending.value = false }
  if (denied) emit('unauthorized')
  window.scrollTo(0, 0)
}
</script>

<template>
  <div class="split mb-5">
    <h1>{{ labels[mode] }}</h1>
    <button v-if="!standalone" class="btn white" :disabled="pending" @click="emit('close')"><ArrowRight />بازگشت</button>
  </div>
  <div v-if="failure" class="warning mb-4" role="alert">
    {{ failure }}
    <bdi v-if="locked && id" class="block select-all">{{ id }}</bdi>
    <button v-else-if="!customer && user" class="btn white mt-3" :disabled="loading" @click="load">
      تلاش دوباره
    </button>
  </div>
  <form v-if="manual && !customer && !user" class="panel max-w-lg" @submit.prevent="validUser(uid) && load()">
    <label>شناسه تلگرام کاربر<input v-model="uid" inputmode="numeric" dir="ltr" class="field" :disabled="loading" /></label>
    <button class="btn mt-4" :disabled="loading || !validUser(uid)"><Search />بررسی کاربر</button>
  </form>
  <p v-if="loading" role="status">بررسی حساب کاربر…</p>
  <div v-else class="grid md:grid-cols-2 gap-5 items-start">
    <section v-if="customer" class="panel">
      <div class="split mb-3 flex-wrap"><h2>کاربر <bdi>{{ customer.user_id }}</bdi></h2>
        <span class="pill" :class="{ neutral: !customer.verified_at }">{{ level(customer) }}</span></div>
      <div class="detail"><span>تاریخ عضویت</span><b>{{ stamp(customer.created_at) }}</b></div>
      <div v-if="customer.phone_suffix" class="detail"><span>شماره موبایل</span><bdi dir="ltr">•••• ••• {{ customer.phone_suffix }}</bdi></div>
      <div v-if="customer.trial" class="detail"><span>تایید شماره</span><b>{{ customer.verified_at ? 'انجام شده' : 'انجام نشده' }}</b></div>
      <div class="detail"><span>{{ customer.trial ? 'موجودی آزمایشی' : 'موجودی' }}</span><b>{{ money(customer.balance) }}</b></div>
      <div class="detail"><span>مانده سقف امروز</span><b>{{ money(customer.remaining) }}</b></div>
      <button v-if="standalone && locked" class="btn white mt-3" @click="emit('close')">بازگشت</button>
      <div v-if="owner" class="actions">
        <button v-if="profile && (customer.verified_at || customer.trial)" class="btn" :disabled="pending" @click="emit('credit', customer)"><Plus />شارژ دستی</button>
        <button v-if="!customer.trial" class="btn white" :disabled="pending" @click="emit('journal', customer.user_id)"><BookOpen />مشاهده دفترکل</button>
        <button v-if="profile" class="btn white" :disabled="pending" @click="emit('identity', customer.user_id)"><FileCheck2 />صف بررسی احراز</button>
      </div>
    </section>
    <fieldset v-if="customer && !locked && manual"
      class="panel grid gap-4" :disabled="pending">
      <label>مبلغ به تومان<input v-model="raw" class="field" inputmode="numeric" /></label>
      <p v-if="issue" class="invalid" role="alert">{{ issue }}</p>
      <label>شناسه انتقال در گردش بانک
        <input v-model="transfer" dir="ltr" maxlength="96" class="field" autocomplete="off" />
      </label>
      <p v-if="transfer && !validTransfer(transfer)" class="invalid">شناسه باید بین ۶ تا ۹۶ رقم یا حرف انگلیسی باشد.</p>
      <ReasonField v-model="reason" />
      <div class="flex flex-wrap gap-3">
        <button class="btn" :disabled="!ready" @click="modal?.show()">
          <Check />بررسی شارژ
        </button>
        <button class="btn white" @click="emit('close')">انصراف</button>
      </div>
    </fieldset>
  </div>
  <Confirmation v-if="customer && !profile" ref="modal" title="تایید شارژ دستی" action="تایید شارژ"
    :reason="reason" :pending="pending" @confirm="submit">
    <p v-if="customer.trial" class="warning">شارژ آزمایشی است و موجودی واقعی را تغییر نمی‌دهد.</p>
    <div class="detail"><span>شناسه کاربر</span><bdi>{{ customer.user_id }}</bdi></div>
    <div class="detail"><span>مبلغ</span><b>{{ money(value) }}</b></div>
    <div class="detail"><span>شناسه انتقال</span><bdi>{{ bank }}</bdi></div>
    <div class="detail flex-wrap"><span>شناسه واریز</span><bdi>{{ id }}</bdi></div>
  </Confirmation>
</template>
