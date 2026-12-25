<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ArrowLeft, Check, Pencil, TriangleAlert } from '@lucide/vue'
import { fa, priceFor } from '../catalog'
import { connected, problem } from '../localApi'
import { confirmRemote, cancelDraft, currentOrder, customer, placeOrder, session } from '../session'
import Account from './checkout/Account.vue'
import OrderFacts from './checkout/OrderFacts.vue'
import Receipt from './checkout/Receipt.vue'
import SignIn from './checkout/SignIn.vue'
import Tracking from './checkout/Tracking.vue'

const props = defineProps<{ page: string }>()
const auth = ['login', 'otp', 'profile']
const steps = ['انتخاب محصول', 'ورود', 'بازبینی', 'پرداخت']
const draft = computed(() => session.draft)
const stage = computed(() => {
  if (props.page === 'payment') return 3
  if (!draft.value || !session.checkout) return 0
  if (auth.includes(props.page)) return 1
  return props.page === 'summary' ? 2 : 0
})
const previousPrice = ref<number>()
const confirmed = ref(false)

// A quote stays fixed once submitted. A stale draft always needs a new confirmation.
function updateQuote() {
  const item = draft.value
  if (!item || connected) return false
  const price = priceFor(item.product, item.amount)
  if (price === item.price && Date.now() - item.quotedAt < 300000) return false
  previousPrice.value = item.price
  item.price = price
  item.quotedAt = Date.now()
  confirmed.value = false
  return true
}
const busy = ref(false)
const error = ref('')
async function submit() {
  if (!confirmed.value || busy.value || !draft.value) return
  if (!connected) {
    if (!updateQuote()) placeOrder()
    return
  }
  busy.value = true
  error.value = ''
  const previous = draft.value.price
  try {
    if (!(await confirmRemote())) {
      previousPrice.value = previous
      confirmed.value = false
    }
  } catch (e) { error.value = problem(e) }
  finally { busy.value = false }
}

watch(() => props.page, page => {
  const redirect = (name: string) => location.replace('#/' + name)
  previousPrice.value = undefined
  confirmed.value = false
  if (auth.includes(page)) {
    if (session.loggedIn) redirect(session.checkout && draft.value ? 'summary' : 'account')
    else if ((page === 'otp' && !session.challenge) || (page === 'profile' && !customer.value)) redirect('login')
    return
  }
  if (!session.loggedIn || !customer.value) {
    session.next = page
    redirect('login')
    return
  }
  if (page === 'summary') {
    if (!draft.value) redirect('orders')
    else updateQuote()
  }
  if (page === 'order' || page === 'payment') {
    if (!currentOrder.value) redirect('orders')
    else if (page === 'payment' && !['unpaid', 'upload', 'fix'].includes(currentOrder.value.stage)) redirect('order')
  }
}, { immediate: true })
</script>

<template>
  <div class="co-shell wrap">
    <ol v-if="stage" class="co-steps" aria-label="مراحل خرید">
      <li v-for="(step, i) in steps" :key="step" :class="{ reached: i <= stage }" :aria-current="i === stage ? 'step' : undefined">
        <span><Check v-if="i < stage" :size="15" /><template v-else>{{ fa(i+1) }}</template></span>{{ step }}
      </li>
    </ol>
    <SignIn v-if="auth.includes(page) && !session.loggedIn" :page="page" />
    <template v-else-if="session.loggedIn">
      <div v-if="page === 'summary' && draft" class="co-card summary">
        <div class="co-heading">
          <h1>خلاصه سفارش</h1>
          <a :href="'#/' + draft.product" class="co-link"><Pencil :size="15" /> ویرایش</a>
        </div>
        <OrderFacts :item="draft" />
        <p v-if="previousPrice !== undefined" class="co-note" role="alert">
          <TriangleAlert :size="18" />
          {{ previousPrice !== draft.price
            ? 'قیمت از ' + fa(previousPrice) + ' به ' + fa(draft.price) + ' تومان تغییر کرد.'
            : 'اعتبار قیمت تمام شد. مبلغ پس از محاسبه دوباره تغییری نکرد.' }}
          مبلغ را دوباره تأیید کنید.
        </p>
        <p>فقط قالب نام کاربری بررسی شده است. پیش از ثبت، مقصد را با حساب تلگرام گیرنده تطبیق دهید.</p>
        <label class="consent"><input v-model="confirmed" type="checkbox"> نام کاربری مقصد و مبلغ را تأیید می‌کنم.</label>
        <p v-if="error" class="co-error" role="alert">{{ error }}</p>
        <button type="button" class="btn" :disabled="!confirmed || busy" @click="submit">
          ثبت سفارش آزمایشی <ArrowLeft :size="18" />
        </button>
        <a class="co-link" href="#/services" @click="cancelDraft">انصراف از خرید</a>
      </div>
      <Account v-else-if="page === 'account' || page === 'orders'" :page="page" />
      <Receipt v-else-if="page === 'payment' && currentOrder" :order="currentOrder" />
      <Tracking v-else-if="page === 'order' && currentOrder" :order="currentOrder" />
    </template>
  </div>
</template>

<style>
.co-shell { padding-block: clamp(22px, 4vw, 56px) clamp(46px, 6vw, 82px); min-height: 65vh; color: var(--ink) }
.co-shell .co-card { border-radius: 24px; padding: clamp(22px, 4vw, 36px); background: #fff; border: 1px solid var(--line); box-shadow: 0 12px 42px #20205208 }
.co-card h1 { font-size: clamp(21px, 3vw, 25px); font-weight: 850; line-height: 1.5; margin: 0 }
.co-card p { color: var(--muted); font-size: 14px; line-height: 1.95; margin: 10px 0 }
.co-card .co-error { color: #ae2d40; text-align: right; font-size: 14px }
.co-card .co-note { display: flex; gap: 8px; text-align: right; color: #864908; background: #fff7e9; padding: 12px; border-radius: 12px; font-size: 13px }
.co-card .co-note svg { flex-shrink: 0; margin-top: 3px }
.co-card dl { margin: 12px 0 18px }
.co-card dl>div { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 9px 0; font-size: 15px }
.co-card bdi { unicode-bidi: isolate }
.co-card dt { color: var(--muted); flex-shrink: 0 }
.co-card dd { margin: 0; font-weight: 650; text-align: left; overflow-wrap: anywhere }
.co-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px }
.co-shell .co-link {
  display: inline-flex; justify-content: center; align-items: center; gap: 6px; background: none;
  border: 0; min-height: 42px; padding: 0; color: var(--brand); font-size: 14px; font-weight: 650
}
.co-shell .co-link:hover:not(:disabled) { text-decoration: underline; text-underline-offset: 4px }
.co-card button:disabled { cursor: not-allowed }
.co-shell .co-link:disabled { color: var(--muted) }
.co-shell .btn:disabled { opacity: 1; background: #eeedf6; color: #656678; box-shadow: none }
.co-icon { display: grid; place-items: center; width: 52px; height: 52px; border-radius: 18px; background: var(--tint); color: var(--brand) }
.co-steps { list-style: none; display: flex; justify-content: space-between; max-width: 520px; padding: 0; margin: 0 auto 30px }
.co-steps li { position: relative; flex: 1; display: flex; flex-direction: column; align-items: center; gap: 8px; color: var(--muted); font-size: 13px }
.co-steps li:not(:first-child)::before { content: ''; position: absolute; top: 14px; width: calc(100% - 46px); right: calc(-50% + 23px); height: 2px; background: #dedfe9 }
.co-steps li.reached::before { background: #c7bdfc }
.co-steps span { display: grid; place-items: center; width: 30px; height: 30px; border-radius: 50%; border: 1px solid #d9dbe7; font-size: 15px; font-weight: 650 }
.co-steps .reached { color: var(--brand); font-weight: 650 }
.co-steps .reached span { background: #ebe8ff; border-color: transparent }
.co-steps [aria-current] span { background: var(--brand); color: white }
.co-card.summary { max-width: 540px; margin: auto }
.co-card.summary .btn { width: 100%; margin: 8px 0 }
.summary>.co-link { display: flex; margin: auto; width: fit-content }
.summary .consent { display: flex; align-items: center; gap: 10px; min-height: 48px; font-size: 14px; font-weight: 600; cursor: pointer }
.summary input { width: 18px; height: 18px; margin: 0; flex-shrink: 0; accent-color: var(--brand) }
@media(max-width: 460px) {
  .co-steps { margin-bottom: 22px }
  .co-steps li { font-size: 11px; white-space: nowrap }
  .co-shell .co-card { padding: 22px 18px; border-radius: 20px }
  .co-card dl>div, .co-shell .co-link { font-size: 13px }
}
</style>
