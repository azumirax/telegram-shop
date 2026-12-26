<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ArrowRight, Check, Landmark, RefreshCw } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import { ApiError, receiptImage, request } from './api'
import { amount, depositEvent, depositReason, latin, methodNames, money, operationError, stamp, stateNames,
  uncertain, validTransfer, type Deposit } from './business'
import { validDecisionReason } from './identity'

const props = defineProps<{ record: Deposit; owner: boolean; csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ close: [message?: string]; unauthorized: [] }>()
const record = props.record
const modal = ref<InstanceType<typeof Confirmation>>()
const failure = ref(''), imageFailure = ref(''), source = ref('')
const viewed = ref(false), loading = ref(false), locked = ref(false)
const raw = ref(''), transfer = ref(''), reason = ref(''), matched = ref(false)
const decisions = { approve: 'تایید واریز', discrepancy: 'ثبت مغایرت', reject: 'رد رسید', resolve: 'تعیین تکلیف مغایرت' }
const outcomes = ['واریزی در بانک ثبت نشده است', 'وجه به پرداخت‌کننده برگشت داده شد', 'انتقال پیش از این ثبت شده است']
const outcome = ref('')
const review = record.method === 'card' && record.has_receipt && record.state === 'review' && !record.issue
const handling = record.method === 'card' && record.issue && props.owner
const canReport = record.method === 'card' && !record.issue && ['review', 'expired', 'rejected', 'settled'].includes(record.state)
const choice = ref<keyof typeof decisions>(handling ? 'resolve' : review ? 'approve' : 'discrepancy')
const bank = computed(() => latin(transfer.value).toUpperCase())
const actual = computed(() => amount(raw.value))
const approve = computed(() => choice.value === 'approve')
const reject = computed(() => choice.value === 'reject')
const description = computed(() => (reject.value ? outcome.value + ' · ' : '') + reason.value.trim())
const validation = computed(() => {
  if (reason.value && (!validDecisionReason(reason.value) || !validDecisionReason(description.value)))
    return 'دلیل و وضعیت وجه را بدون اطلاعات شخصی یا شناسه بانکی و تا ۱۶۰ نویسه بنویسید.'
  if (reject.value || handling) return ''
  if (actual.value !== null && !Number.isSafeInteger(actual.value)) return 'مبلغ را با عدد صحیح مثبت به تومان وارد کنید.'
  if (approve.value && actual.value && actual.value !== record.amount)
    return 'مبلغ‌ها برابر نیستند. گزینه ثبت مغایرت را انتخاب کنید.'
  if (bank.value && !validTransfer(transfer.value)) return 'شناسه بانکی باید بین ۶ تا ۹۶ حرف انگلیسی یا رقم باشد.'
  return ''
})
const ready = computed(() => {
  if (locked.value || pending.value || validation.value || !validDecisionReason(reason.value)) return false
  if (handling) return choice.value === 'resolve'
  if (choice.value === 'discrepancy') return canReport
  if (!review || !viewed.value) return false
  if (approve.value) return matched.value && actual.value === record.amount && validTransfer(transfer.value)
  if (reject.value) return outcomes.includes(outcome.value)
  return false
})

let controller: AbortController | undefined
function clearImage() {
  controller?.abort()
  controller = undefined
  loading.value = viewed.value = matched.value = false
  modal.value?.dismiss()
  if (source.value) URL.revokeObjectURL(source.value)
  source.value = ''
}
function invalidImage() {
  clearImage()
  imageFailure.value = 'تصویر رسید بارگیری نشد. دوباره تلاش کنید.'
}
async function load() {
  if (!record.has_receipt || loading.value || locked.value) return
  clearImage()
  loading.value = true
  imageFailure.value = ''
  controller = new AbortController()
  const { signal } = controller
  try {
    const image = await receiptImage(record.id, signal)
    if (signal.aborted) return
    if (!image.size || image.type !== 'image/jpeg') return invalidImage()
    source.value = URL.createObjectURL(image)
  } catch (error) {
    if (signal.aborted) return
    invalidImage()
    if (error instanceof ApiError && [401, 403].includes(error.status)) {
      locked.value = true
      emit('unauthorized')
    } else if (error instanceof ApiError && error.status === 404) {
      imageFailure.value = 'تصویر رسید در دسترس نیست. بارگیری دوباره را امتحان کنید.'
    }
  } finally {
    if (!signal.aborted) loading.value = false
  }
}
function decoded(event: Event) {
  const img = event.currentTarget as HTMLImageElement
  viewed.value = !document.hidden && !!img.naturalWidth && img.currentSrc === source.value
}
function hide() { if (document.hidden) clearImage() }
onMounted(() => {
  void load()
  document.addEventListener('visibilitychange', hide)
  window.addEventListener('pagehide', clearImage)
})
onUnmounted(() => {
  document.removeEventListener('visibilitychange', hide)
  window.removeEventListener('pagehide', clearImage)
  clearImage()
})

async function submit() {
  if (!ready.value) return
  const action = choice.value
  const discrepancy = action === 'resolve' || action === 'discrepancy'
  const details = { id: record.id, user_id: record.user_id, revision: record.revision, amount: record.amount,
    reason: description.value, confirmed: true }
  const body = discrepancy ? { ...details, resolved: handling, bank_amount: handling ? null : actual.value,
    transfer: handling ? null : bank.value || null } : {
    ...details, approve: approve.value, matched: approve.value && matched.value, resolved: reject.value,
    transfer: approve.value ? bank.value : null, bank_amount: approve.value ? actual.value : null,
  }
  const expected = { approve: 'settled', reject: 'rejected', discrepancy: 'issue', resolve: 'resolved' }
  const results = {
    approve: 'واریز ' + money(record.amount) + ' تایید شد. شناسه پیگیری ' + record.id,
    reject: 'رسید رد شد. موجودی تغییر نکرد.',
    discrepancy: 'مغایرت برای پیگیری مالک ثبت شد. موجودی تغییر نکرد.',
    resolve: 'پیگیری مغایرت پایان یافت. موجودی تغییر نکرد.',
  }
  pending.value = true
  failure.value = ''
  let denied = false
  try {
    const result = await request<{ state: string }>(discrepancy ? 'discrepancy' : 'review', body, props.csrf)
    if (result.state !== expected[action]) throw new Error('Unconfirmed')
    locked.value = true
    clearImage()
    emit('close', results[action])
  } catch (error) {
    denied = error instanceof ApiError && [401, 403].includes(error.status)
    locked.value = denied || uncertain(error) || error instanceof ApiError && error.status === 409
    failure.value = operationError(error) + (error instanceof ApiError && error.status === 409
      ? ' برای پیگیری به فهرست واریزها برگردید و آخرین وضعیت را بررسی کنید.' : '')
    if (locked.value) clearImage()
  } finally { pending.value = false }
  if (denied) emit('unauthorized')
  window.scrollTo(0, 0)
}
</script>

<template>
  <div class="split mb-5">
    <h1>{{ record.issue ? 'پیگیری مغایرت' : review ? 'بررسی رسید' : 'جزئیات واریز' }}</h1>
    <button class="btn white" :disabled="pending" @click="emit('close')"><ArrowRight />بازگشت</button>
  </div>
  <p v-if="failure" class="warning mb-4" role="alert">{{ failure }}</p>
  <div class="grid md:grid-cols-2 items-start gap-5">
    <section class="panel">
      <div class="split mb-3 flex-wrap"><h2>{{ methodNames[record.method] }}</h2>
        <span class="pill">{{ stateNames[record.state] }}</span></div>
      <p v-if="record.sandbox" class="warning">این واریز آزمایشی است و موجودی واقعی را تغییر نمی‌دهد.</p>
      <div class="detail"><span>شناسه کاربر</span><bdi class="select-all">{{ record.user_id }}</bdi></div>
      <div class="detail"><span>سطح احراز</span><b>{{ record.sandbox && record.level === 1 ? 'سطح اول آزمایشی' : ['تایید نشده', 'تایید شماره', 'احراز کامل'][record.level] }}</b></div>
      <div class="detail"><span>مبلغ درخواست</span><strong>{{ money(record.amount) }}</strong></div>
      <div class="detail flex-wrap"><span>شناسه واریز</span><bdi class="select-all">{{ record.id }}</bdi></div>
      <div class="detail"><span>زمان ثبت</span><b>{{ stamp(record.created_at) }}</b></div>
      <template v-if="record.has_receipt && !locked">
        <p v-if="loading" role="status">دریافت تصویر رسید…</p>
        <div v-else-if="source" class="p-3 rounded-xl bg-pale">
          <img :src="source" alt="تصویر رسید" class="w-full rounded-lg" draggable="false" @contextmenu.prevent
            @load="decoded" @error="invalidImage" />
        </div>
        <div v-else class="grid gap-2">
          <p v-if="imageFailure" class="warning" role="alert">{{ imageFailure }}</p>
          <button class="btn white" :disabled="pending" @click="load"><RefreshCw />بارگیری دوباره</button>
        </div>
      </template>
      <div v-if="record.received_at" class="detail"><span>دریافت رسید</span><b>{{ stamp(record.received_at) }}</b></div>
      <div v-if="record.reason" class="detail flex-wrap"><span>دلیل ثبت شده</span><b>{{ depositReason(record.reason) }}</b></div>
      <div v-if="record.issue_reason" class="detail flex-wrap"><span>دلیل پیگیری</span><b>{{ depositReason(record.issue_reason) }}</b></div>
      <div v-if="owner && record.related_id" class="detail flex-wrap">
        <span>شناسه واریز مرتبط</span><bdi class="select-all">{{ record.related_id }}</bdi>
      </div>
      <p v-if="record.state === 'expired'" class="warning mt-4">این درخواست از سوابق منقضی شده است. شارژ خودکار انجام نمی‌شود.</p>
      <p v-if="record.issue" class="warning mt-4">
        {{ record.state === 'review' ? 'تا تعیین تکلیف مالک، تایید یا رد رسید متوقف است.' : 'ادعای پرداخت برای پیگیری مالک ثبت شده است. شارژ خودکار انجام نمی‌شود.' }}
      </p>
      <p v-if="record.state === 'unknown' || record.state === 'sending'" class="warning mt-4">
        پاسخ قطعی درگاه دریافت نشده است. پرداخت را تکرار نکنید.
      </p>
      <details v-if="owner && record.history?.length" class="mt-4 pt-4 border-t border-line">
        <summary class="cursor-pointer font-semibold">سابقه واریز</summary>
        <div class="detail"><span>ایجاد درخواست</span><b>{{ stamp(record.created_at) }}</b></div>
        <div v-for="(entry, i) in record.history" :key="i" class="py-3 border-t border-line">
          <b>{{ depositEvent(entry.event) }}</b>
          <small class="block text-muted">
            {{ stamp(entry.created_at) }} · {{ entry.actor_id ? 'شناسه ' + entry.actor_id : 'سامانه' }}
          </small>
          <p v-if="entry.reason" class="text-sm">{{ depositReason(entry.reason) }}</p>
          <div v-if="entry.bank_amount != null" class="detail"><span>مبلغ واقعی</span><b>{{ money(entry.bank_amount) }}</b></div>
          <div v-if="entry.related_id" class="detail flex-wrap">
            <span>شناسه واریز مرتبط</span><bdi class="select-all">{{ entry.related_id }}</bdi>
          </div>
        </div>
      </details>
    </section>
    <form v-if="!locked && (handling || canReport)" class="panel" @submit.prevent="ready && modal?.show()">
      <div class="split border-b border-line mb-5 pb-4"><h2>{{ handling ? 'پیگیری مالک' : review ? 'تطبیق با بانک' : 'ثبت مغایرت' }}</h2><Landmark /></div>
      <fieldset class="grid gap-4" :disabled="pending">
        <p v-if="handling" class="warning">بستن پیگیری فقط مغایرت را رفع می‌کند. موجودی تغییر نمی‌کند.</p>
        <template v-else>
          <label v-if="review">تصمیم<select class="field" v-model="choice" @change="matched = false">
            <option value="approve">تایید واریز</option>
            <option value="discrepancy">ثبت مغایرت</option>
            <option value="reject">رد رسید</option>
          </select></label>
          <label v-if="reject">وضعیت وجه<select class="field" v-model="outcome">
            <option disabled value="">انتخاب کنید</option>
            <option v-for="label in outcomes" :key="label">{{ label }}</option>
          </select></label>
          <template v-else>
            <label>مبلغ واقعی در گردش بانک به تومان<input v-model="raw" class="field" inputmode="numeric"
              autocomplete="off" @input="matched = false" /></label>
            <label>شناسه انتقال در گردش بانک<input v-model="transfer" class="field" dir="ltr" maxlength="96"
              autocomplete="off" @input="matched = false" /></label>
            <label v-if="approve" class="flex gap-2 items-center">
              <input v-model="matched" type="checkbox" :disabled="!viewed" />تصویر رسید و واریز را با گردش بانک تطبیق دادم.
            </label>
            <p v-else class="hint">در صورت دسترسی، مبلغ و شناسه بانکی را وارد کنید. مغایرت بدون تغییر موجودی برای مالک ثبت می‌شود.</p>
          </template>
        </template>
        <label>{{ handling ? 'نتیجه پیگیری' : reject ? 'دلیل رد و شرح تعیین تکلیف وجه' : 'دلیل بررسی' }}
          <input v-model="reason" class="field" required autocomplete="off" placeholder="بدون اطلاعات شخصی یا شناسه بانکی" /></label>
        <p v-if="validation" class="invalid" role="alert">{{ validation }}</p>
        <button class="btn" :disabled="!ready"><Check />مرور و ثبت نتیجه</button>
      </fieldset>
    </form>
  </div>
  <Confirmation ref="modal" title="ثبت نتیجه بررسی" action="تایید و ثبت"
    :reason="description" :pending="pending" @confirm="submit">
    <span v-if="record.sandbox" class="pill neutral">آزمایشی</span>
    <div class="detail"><span>تصمیم</span><b>{{ decisions[choice] }}</b></div>
    <div class="detail"><span>شناسه کاربر</span><bdi>{{ record.user_id }}</bdi></div>
    <div class="detail flex-wrap"><span>شناسه واریز</span><bdi>{{ record.id }}</bdi></div>
    <div class="detail"><span>مبلغ درخواست</span><b>{{ money(record.amount) }}</b></div>
    <div v-if="!reject && actual" class="detail"><span>مبلغ واقعی</span><b>{{ money(actual) }}</b></div>
    <div v-if="!reject && bank" class="detail"><span>شناسه انتقال</span><bdi>{{ bank }}</bdi></div>
    <p v-if="!approve" class="text-sm py-3">موجودی کیف پول تغییر نمی‌کند.</p>
  </Confirmation>
</template>
