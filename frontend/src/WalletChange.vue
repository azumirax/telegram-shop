<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ApiError, request } from './api'
import { stamp } from './business'
import { denied, failureText } from './ton'
import { matches, mayChange, reasons, roles, trialAddress, type Proposal, type Role, type Wallets } from './tonWallets'
import OwnerProof from './OwnerProof.vue'
import WalletText from './WalletText.vue'

const props = defineProps<{ role: Role; data: Wallets; csrf: string }>()
const emit = defineEmits<{ saved: [data: Wallets]; unauthorized: []; cancel: []; refresh: [] }>()
const pending = defineModel<boolean>('pending', { required: true })
const address = ref(''), reason = ref(''), error = ref(''), stale = ref(false)
const proposal = ref<Proposal>(), expired = ref(false)
const previous = computed(() => props.data[props.role])
const options = computed(() => reasons.filter(r => {
  if (r === 'ثبت اولین کیف') return !previous.value
  if (r === 'تغییر مسیر دریافت') return props.role === 'receive'
  if (r === 'بازگشت به کیف قبلی') return props.data.previous.some(wallet => wallet.role === props.role)
  return !!previous.value
}))
watch(proposal, (value, _, cleanup) => {
  if (!value) return
  const remaining = Date.parse(value.expires_at) - Date.now()
  expired.value = !(remaining > 0)
  if (!expired.value) {
    const timer = setTimeout(() => { expired.value = true }, remaining)
    cleanup(() => clearTimeout(timer))
  }
})
function paste(e: ClipboardEvent) {
  if (!trialAddress(e.clipboardData?.getData('text') ?? '')) {
    e.preventDefault()
    address.value = ''
    error.value = 'فقط آدرس عمومی شبکه آزمایشی با شروع 0Q رو کپی کنین.'
  }
}
const authorizedBody = computed(() => proposal.value && proposal.value.verified ? {
  id: proposal.value.id, revision: props.data.revision, reason: proposal.value.reason, confirmed: true,
} : undefined)
async function submit(action: 'prepare' | 'check' | 'confirm', authorized?: object) {
  const { role, data, csrf } = props, { revision } = data
  if (stale.value || pending.value || !mayChange(data, role)) return
  error.value = ''
  if (!trialAddress(address.value) || [data.receive?.address, data.sale?.address].includes(address.value)) {
    error.value = 'آدرس عمومی شبکه آزمایشی با شروع 0Q رو وارد کنین. آدرس دو کیف باید جدا باشه.'
    return
  }
  if (!options.value.includes(reason.value)) {
    error.value = 'دلیل تغییر رو انتخاب کنین.'
    return
  }
  const current = proposal.value
  if (current && Date.parse(current.expires_at) <= Date.now()) expired.value = true
  if (expired.value || (action === 'prepare' ? !!current : !current)) return
  if (action === 'confirm' && (!current?.verified || !authorized)) return
  pending.value = true
  try {
    if (current && action === 'confirm') {
      const result = await request<Wallets>('ton/wallets/confirm', authorized, csrf)
      if (result.network !== data.network || result[role]?.address !== current.address) throw new Error()
      emit('saved', result)
      return
    }
    const next = current
      ? await request<Proposal>('ton/wallets/proposal/' + encodeURIComponent(current.id))
      : await request<Proposal>('ton/wallets/prepare', { role, revision, address: address.value, reason: reason.value }, csrf)
    if (!matches(next, data, role, address.value, reason.value) ||
      (current && (current.id !== next.id || current.challenge !== next.challenge || current.expires_at !== next.expires_at))) {
      stale.value = true
      error.value = 'اطلاعات درخواست با این صفحه نمی‌خونه. آخرین وضعیت رو بگیرین.'
      return
    }
    proposal.value = next
  } catch (e) {
    if (denied(e)) {
      pending.value = false
      emit('unauthorized')
    } else if (e instanceof ApiError && [409, 404].includes(e.status)) {
      stale.value = true
      error.value = 'درخواست دیگه معتبر نیست یا وضعیت کیف عوض شده. آخرین وضعیت رو بگیرین.'
    } else if (action === 'confirm') {
      stale.value = true
      error.value = 'نتیجه ثبت مشخص نیست. اول آخرین وضعیت و سابقه رو ببینین.'
    } else if (e instanceof ApiError && [400, 422].includes(e.status)) {
      error.value = 'درخواست پذیرفته نشد. آدرس، شبکه و نوع کیف رو بررسی کنین.'
    } else {
      error.value = failureText(e)
    }
  } finally {
    pending.value = false
  }
}
</script>

<template>
  <h3>مرور تغییر کیف {{ roles[role] }}</h3>
  <WalletText v-if="previous" label="آدرس قبلی" :value="previous.address" />
  <p v-else>هنوز آدرسی برای این کیف ثبت نشده.</p>
  <form v-if="!proposal && !stale" @submit.prevent="submit('prepare')">
    <fieldset class="min-w-0" :disabled="pending">
      <label class="block mt-4">آدرس عمومی تازه
        <input class="field" dir="ltr" autocomplete="off" autocapitalize="none" spellcheck="false"
          v-model="address" @paste="paste" @input="error = ''">
      </label>
      <p class="hint mt-2">آدرس ۴۸ حرفی کیف V5R1 روی شبکه آزمایشی رو وارد کنین. باید با <bdi>0Q</bdi> شروع بشه.</p>
      <label class="block mt-4">دلیل تغییر
        <select class="field" v-model="reason">
          <option value="" disabled>انتخاب کنین</option>
          <option v-for="item in options" :key="item">{{ item }}</option>
        </select>
      </label>
      <button class="btn mt-4">درخواست بررسی مالکیت</button>
    </fieldset>
  </form>
  <template v-if="proposal">
    <WalletText label="آدرس تازه" :value="proposal.address" />
    <div class="detail"><span>شبکه و نوع کیف</span><b>آزمایشی · <bdi>V5R1</bdi></b></div>
    <div class="detail flex-wrap"><span>دلیل تغییر</span><b>{{ proposal.reason }}</b></div>
    <div class="detail flex-wrap"><span>مهلت تایید به وقت تهران</span><b>{{ stamp(proposal.expires_at) }}</b></div>
    <div class="detail flex-wrap"><span>مالکیت آدرس</span><b>{{ expired ? 'مهلت تموم شد' : proposal.verified ? 'تایید شد' : 'منتظر تایید بیرون از پنل' }}</b></div>
    <template v-if="!proposal.verified && !expired && !stale">
      <p>متن زیر رو بدون تغییر به ابزار تایید مالکیت خارج از پنل بدین. بعد، نتیجه رو اینجا بررسی کنین.</p>
      <p v-if="role === 'sale'">امضاکننده جدا هم باید برای همین کیف فروش تایید بشه.</p>
      <WalletText label="متن بررسی مالکیت" :value="proposal.challenge" />
      <button class="btn white mt-3" :disabled="pending" @click="submit('check')">بررسی نتیجه تایید</button>
    </template>
    <p v-if="expired" class="warning mt-4">مهلت این درخواست تموم شد. آخرین وضعیت رو بگیرین و دوباره درخواست بدین.</p>
    <p v-else-if="!stale" class="warning mt-4">
      قبل از تایید، آدرس‌ها رو کامل بررسی کنین.
      <template v-if="role === 'receive' && previous">فاکتورهای باز ({{ previous.open }}) به آدرس قبلی وصل می‌مونن.</template>
      <template v-else>با این تغییر، فروش یا ارسال خودکار روشن نمی‌شه.</template>
    </p>
  </template>
  <p v-if="error" class="warning mt-3" role="alert">{{ error }}</p>
  <OwnerProof v-if="authorizedBody && !stale && !expired" :pending="pending"
    :intent="{ csrf, path: 'ton/wallets/confirm', body: authorizedBody, submit: body => submit('confirm', body) }"
    label="تایید تغییر برای درخواست‌های تازه" cancel-label="فعلا منصرف شدم"
    @cancel="emit('cancel')" @reload="emit('refresh')" @unauthorized="emit('unauthorized')" />
  <div v-else class="actions">
    <button v-if="stale || expired" class="btn" :disabled="pending" @click="emit('refresh')">دریافت آخرین وضعیت</button>
    <button v-else-if="proposal" class="btn" disabled>تایید تغییر برای درخواست‌های تازه</button>
    <button class="btn white" :disabled="pending" @click="emit('cancel')">فعلا منصرف شدم</button>
  </div>
</template>
