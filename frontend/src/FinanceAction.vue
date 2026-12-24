<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { ArrowRight, BookOpen, Check, CircleX, FileCheck2, Plus, Search } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import ReasonField from './ReasonField.vue'
import { ApiError, errorMessage, request } from './api'
import { amount, latin, level, methodNames, money, operationError, stamp, stateNames,
  uncertain, validTransfer, validUser, type Customer, type Deposit, type Page, type Policy } from './business'
import { validReason } from './model'

const props = defineProps<{
  csrf: string; mode: 'credit' | 'profile' | 'review'; deposit?: Deposit; user?: Customer
}>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{
  unauthorized: []; close: [message?: string]; journal: [uid: number]; credit: [user: Customer]; identity: [uid: number]
}>()
const labels = { credit: 'شارژ دستی', profile: 'حساب کاربر', review: 'جزئیات واریز' }
const modal = ref<InstanceType<typeof Confirmation>>()
const record = props.deposit
const customer = shallowRef<Customer>()
const policy = shallowRef<Policy>()
const transfer = ref(''), raw = ref(''), uid = ref(''), reason = ref('')
const checked = ref(false), approve = ref(false), locked = ref(false)
const failure = ref(''), loading = ref(false)
const canReview = record?.method === 'card' && record.state === 'review' && !!record.receipt_message
const manual = props.mode === 'credit', profile = props.mode === 'profile'
const value = computed(() => record ? record.amount : amount(raw.value))
const bank = computed(() => latin(transfer.value).toUpperCase())
const issue = computed(() => {
  if (!manual || !customer.value || !policy.value) return ''
  const { rules } = policy.value
  if (!rules.methods.includes('manual')) return 'شارژ دستی در تنظیمات غیرفعال است.'
  if (!customer.value.verified_at) return 'شماره این کاربر هنوز تایید نشده است.'
  if (!customer.value.remaining) return 'امروز امکان شارژ این حساب وجود ندارد.'
  const n = value.value
  if (n === null) return ''
  if (!Number.isSafeInteger(n)) return 'مبلغ را به تومان و با عدد صحیح مثبت وارد کنید.'
  if (n > customer.value.remaining) return 'مبلغ از مانده سقف امروز بیشتر است.'
  if (rules.minimum && n < rules.minimum) return 'حداقل شارژ ' + money(rules.minimum) + ' است.'
  if (rules.maximum && n > rules.maximum) return 'حداکثر شارژ ' + money(rules.maximum) + ' است.'
  return ''
})
const action = computed(() => manual ? 'تایید شارژ' : approve.value ? 'تایید و افزایش موجودی' : 'تایید رد رسید')
const ready = computed(() => !!customer.value && !pending.value && !loading.value && !locked.value
  && validReason(reason.value)
  && (manual ? !!policy.value && !!value.value && !issue.value && validTransfer(bank.value) : canReview))
const id = record?.id ?? (manual ? crypto.randomUUID() : undefined)
const controller = new AbortController()
onUnmounted(() => controller.abort())
async function load() {
  const target = record?.user_id ?? props.user?.user_id ?? Number(latin(uid.value))
  if (loading.value || !validUser(String(target))) return
  loading.value = true
  failure.value = ''
  try {
    if (manual) policy.value = await request<Policy>('rules', undefined, undefined, controller.signal)
    const result = await request<Page<Customer>>('customers?q=' + target, undefined, undefined, controller.signal)
    customer.value = result.items.find(c => c.user_id === target)
    if (!customer.value) failure.value = 'کاربری با این شناسه پیدا نشد.'
  } catch (error) {
    if (controller.signal.aborted) return
    failure.value = errorMessage(error)
    if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
  } finally { loading.value = false }
}
onMounted(() => { if (props.user || record) void load() })
function review(accept: boolean) {
  if (!ready.value || (canReview && accept && (!validTransfer(bank.value) || !checked.value))) return
  approve.value = accept
  modal.value?.show()
}
async function submit() {
  if (!ready.value || !customer.value || (canReview && approve.value && (!checked.value || !validTransfer(bank.value)))) return
  const details = { user_id: customer.value.user_id, reason: reason.value.trim(), confirmed: true }
  const body = { ...details, id, amount: value.value, transfer: manual || approve.value ? bank.value : null,
    ...(manual ? {} : { approve: approve.value, matched: approve.value && checked.value }) }
  const expected = manual || approve.value ? 'settled' : 'rejected'
  pending.value = true
  failure.value = ''
  let denied = false
  try {
    const result = await request<{ state: string }>(props.mode, body, props.csrf)
    if (result.state !== expected) throw new Error('Unconfirmed')
    locked.value = true
    emit('close', expected === 'rejected' ? 'رسید رد شد. موجودی تغییر نکرد.' :
      'واریز ' + money(value.value) + ' تایید شد. شناسه پیگیری ' + id)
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
    <h1>{{ canReview ? 'بررسی رسید' : labels[mode] }}</h1>
    <button class="btn white" :disabled="pending" @click="emit('close')"><ArrowRight />بازگشت</button>
  </div>
  <div v-if="failure" class="warning mb-4" role="alert">
    {{ failure }}
    <bdi v-if="locked && id" class="block select-all">{{ id }}</bdi>
    <button v-else-if="!customer && (record || user)" class="btn white mt-3" :disabled="loading" @click="load">
      تلاش دوباره
    </button>
  </div>
  <form v-if="manual && !customer && !user" class="panel max-w-lg" @submit.prevent="validUser(uid) && load()">
    <label>شناسه تلگرام کاربر<input v-model="uid" inputmode="numeric" dir="ltr" class="field" :disabled="loading" /></label>
    <button class="btn mt-4" :disabled="loading || !validUser(uid)"><Search />بررسی کاربر</button>
  </form>
  <p v-if="loading" role="status">بررسی حساب کاربر…</p>
  <div v-else class="grid md:grid-cols-2 gap-5 items-start">
    <section v-if="record" class="panel">
      <div class="split mb-3 flex-wrap"><h2>{{ methodNames[record.method] }}</h2><span class="pill">{{ stateNames[record.state] }}</span></div>
      <div class="detail"><span>مبلغ</span><strong>{{ money(record.amount) }}</strong></div>
      <div class="detail flex-wrap"><span>شناسه واریز</span><bdi class="select-all">{{ record.id }}</bdi></div>
      <div class="detail"><span>زمان ثبت</span><b>{{ stamp(record.created_at) }}</b></div>
      <div v-if="record.state === 'open'" class="detail"><span>مهلت پرداخت</span><b>{{ stamp(record.expires_at) }}</b></div>
      <div v-if="record.receipt_message" class="detail"><span>شناسه پیام رسید</span><bdi>{{ record.receipt_message }}</bdi></div>
      <p v-if="canReview" class="mt-4 text-sm bg-pale rounded-xl p-3">
        پیش از تایید، مبلغ و شناسه واریز را با گردش حساب بانک تطبیق دهید.
      </p>
      <p v-if="record.state === 'unknown' || record.state === 'sending'" class="warning mt-4">
        پاسخ قطعی درگاه دریافت نشده است. پرداخت را تکرار نکنید.
      </p>
    </section>
    <section v-if="customer" class="panel">
      <div class="split mb-3 flex-wrap"><h2>کاربر <bdi>{{ customer.user_id }}</bdi></h2>
        <span class="pill" :class="{ neutral: !customer.verified_at }">{{ level(customer) }}</span></div>
      <div class="detail"><span>تاریخ عضویت</span><b>{{ stamp(customer.created_at) }}</b></div>
      <div v-if="customer.phone_suffix" class="detail"><span>شماره موبایل</span><bdi dir="ltr">•••• ••• {{ customer.phone_suffix }}</bdi></div>
      <div class="detail"><span>موجودی</span><b>{{ money(customer.balance) }}</b></div>
      <div class="detail"><span>مانده سقف امروز</span><b>{{ money(customer.remaining) }}</b></div>
      <div class="actions">
        <button v-if="profile && customer.verified_at" class="btn" :disabled="pending" @click="emit('credit', customer)"><Plus />شارژ دستی</button>
        <button class="btn white" :disabled="pending" @click="emit('journal', customer.user_id)"><BookOpen />مشاهده دفترکل</button>
        <button v-if="profile" class="btn white" :disabled="pending" @click="emit('identity', customer.user_id)"><FileCheck2 />صف بررسی احراز</button>
      </div>
    </section>
    <fieldset v-if="customer && !locked && (manual || canReview)"
      class="panel grid gap-4" :class="{ 'md:col-span-2': canReview }" :disabled="pending">
      <label v-if="manual">مبلغ به تومان<input v-model="raw" class="field" inputmode="numeric" /></label>
      <p v-if="issue" class="invalid" role="alert">{{ issue }}</p>
      <label>شناسه انتقال در گردش بانک
        <input v-model="transfer" dir="ltr" maxlength="96" class="field" autocomplete="off" />
      </label>
      <p v-if="transfer && !validTransfer(transfer)" class="invalid">شناسه باید بین ۶ تا ۹۶ رقم یا حرف انگلیسی باشد.</p>
      <label v-if="canReview" class="flex items-center gap-2"><input v-model="checked" type="checkbox" />واریز را در گردش حساب بانک بررسی کردم.</label>
      <ReasonField v-model="reason" />
      <div class="flex flex-wrap gap-3">
        <button class="btn" :disabled="!ready || canReview && (!checked || !validTransfer(transfer))" @click="review(true)">
          <Check />{{ manual ? 'بررسی شارژ' : 'تایید واریز' }}
        </button>
        <button v-if="canReview" class="btn white" :disabled="!ready" @click="review(false)"><CircleX />رد رسید</button>
        <button v-else class="btn white" @click="emit('close')">انصراف</button>
      </div>
    </fieldset>
  </div>
  <Confirmation v-if="customer && !profile" ref="modal" :title="action" :action="action"
    :reason="reason" :pending="pending" @confirm="submit">
    <div class="detail"><span>شناسه کاربر</span><bdi>{{ customer.user_id }}</bdi></div>
    <div class="detail"><span>مبلغ</span><b>{{ money(value) }}</b></div>
    <div v-if="approve" class="detail"><span>شناسه انتقال</span><bdi>{{ bank }}</bdi></div>
    <div class="detail flex-wrap"><span>شناسه واریز</span><bdi>{{ id }}</bdi></div>
  </Confirmation>
</template>
