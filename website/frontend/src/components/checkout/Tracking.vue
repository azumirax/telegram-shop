<script setup lang="ts">
import { api, connected, problem } from '../../localApi'
import { fromServer } from '../../session'
import { computed, ref } from 'vue'
import { Check, CircleAlert, Headphones } from '@lucide/vue'
import { supportUrl } from '../../info'
import type { Order, Stage } from '../../session'
import { status } from './status'
import OrderFacts from './OrderFacts.vue'

const props = defineProps<{ order: Order }>()
const stage = computed(() => props.order.stage)
const open = computed(() => ['unpaid', 'upload', 'fix'].includes(stage.value))
const details: Record<Stage, string> = {
  unpaid: 'هنوز رسیدی ثبت نشده است. می‌توانید به صفحه پرداخت برگردید یا سفارش پرداخت‌نشده را لغو کنید.',
  upload: 'برای ادامه، تصویر آزمایشی را انتخاب و ثبت کنید.',
  review: 'رسید آزمایشی دریافت شد. دریافت رسید به معنی تأیید پرداخت یا تحویل سفارش نیست.',
  mismatch: 'مغایرت واریز در حال بررسی است. تا اعلام نتیجه دوباره واریز نکنید.',
  fix: 'تصویر خوانا نیست. رسید واضح‌تری روی همین سفارش ثبت کنید و دوباره واریز نکنید.',
  rejected: 'مشخصات رسید با این سفارش مطابقت ندارد. برای بررسی، کد پیگیری را به پشتیبانی بدهید.',
  paid: 'در این نمونه، بررسی پرداخت تمام شده و سفارش در صف انجام است.',
  fulfilling: 'در این نمونه، سفارش در دست انجام است. نتیجه را همین‌جا می‌بینید.',
  complete: 'این نمونه وضعیت پس از تحویل را نشان می‌دهد. محصولی به حساب تلگرام فرستاده نشده است.',
  cancelled: 'سفارش لغو شده است. اگر قبلاً واریز کرده‌اید با پشتیبانی تماس بگیرید.',
  refunded: 'این نمونه وضعیت پس از استرداد را نشان می‌دهد. پولی منتقل نشده است.',
}
const transitions: Partial<Record<Stage, Stage[]>> = {
  review: ['fix', 'rejected', 'paid'], paid: ['fulfilling', 'refunded'], fulfilling: ['complete'],
}
const payment = computed(() => {
  if (['paid', 'fulfilling', 'complete'].includes(stage.value)) return 'تأییدشده'
  if (stage.value === 'review') return 'در انتظار بررسی'
  if (stage.value === 'refunded') return 'بازگشت وجه'
  return 'تأییدنشده'
})
const delivery = computed(() => {
  if (stage.value === 'complete') return 'تحویل‌شده'
  if (stage.value === 'fulfilling') return 'در حال انجام'
  if (stage.value === 'paid') return 'در صف'
  return 'انجام نشده'
})
const error = ref('')
async function refresh(cancel = false) {
  if (!connected) { if (cancel) props.order.stage = 'cancelled'; return }
  error.value = ''
  try {
    const path = 'orders/' + props.order.id + (cancel ? '/cancel' : '')
    const item = await api<Order>(path, cancel ? {} : undefined)
    Object.assign(props.order,{reason: undefined},fromServer(item))
  } catch (e) { error.value = problem(e) }
}
</script>

<template>
  <div class="co-card tracking">
    <div class="co-heading"><h1>پیگیری سفارش</h1><a href="#/orders" class="co-link">سفارش‌های من</a></div>
    <div class="result" :class="{ attention: ['fix', 'rejected', 'mismatch'].includes(stage) }" role="status">
      <strong>
        <Check v-if="['review','complete','paid'].includes(stage)" :size="19" />
        <CircleAlert v-else :size="19" />
        {{ status[stage] }}
      </strong>
      <p>{{ order.reason || details[stage] }}</p>
    </div>
    <dl>
      <div><dt>کد پیگیری</dt><dd><bdi dir="ltr">{{ order.id }}</bdi></dd></div>
      <div><dt>ثبت سفارش</dt><dd>{{ new Date(order.created).toLocaleString('fa-IR', {
        dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Tehran',
      }) }} تهران</dd></div>
      <div><dt>رسید</dt><dd>{{ order.receipts ? (order.receipts > 1 ? 'اصلاح و ثبت شد' : 'ثبت شد') : 'ثبت نشده' }}</dd></div>
      <div><dt>پرداخت</dt><dd>{{ payment }}</dd></div>
      <div><dt>تحویل</dt><dd>{{ delivery }}</dd></div>
    </dl>
    <OrderFacts :item="order" />
    <a v-if="open" class="btn" href="#/payment">{{ stage === 'fix' ? 'اصلاح رسید' : 'ادامه سفارش' }}</a>
    <button v-if="stage === 'unpaid' || stage === 'upload'" class="co-link" @click="refresh(true)">
      واریز نکردم، لغو سفارش
    </button>
    <button v-if="connected" class="co-link" @click="refresh()">به‌روزرسانی وضعیت</button>
    <p v-if="error" role="alert" class="co-error">{{ error }}</p>
    <details v-if="!connected && transitions[stage]" :key="stage">
      <summary>شبیه‌سازی نتیجه بررسی</summary>
      <p>برای دیدن مرحله بعد در این نمونه، یکی از وضعیت‌ها را انتخاب کنید.</p>
      <div class="states">
        <button v-for="next in transitions[stage]" :key="next" class="btn secondary" @click="order.stage = next">
          {{ status[next] }}
        </button>
      </div>
    </details>
    <a :href="supportUrl" target="_blank" rel="noopener noreferrer" class="co-link">
      <Headphones :size="16" /> پشتیبانی تلگرام
    </a>
  </div>
</template>

<style scoped>
.tracking { max-width: 580px; margin: auto }
.result { margin-top: 18px; padding: 16px 18px; border-radius: 14px; background: #edfaf7; color: #146551 }
.result strong { display: flex; align-items: center; gap: 8px }
.result p { margin: 6px 0 0; color: inherit }
.attention { background: #fff4eb; color: #933609 }
.tracking>.btn { width: 100%; margin: 6px 0 }
.tracking>.co-link { display: flex; width: fit-content; margin: 10px auto 0 }
details { border: 1px solid var(--line); border-radius: 16px; padding: 6px 16px }
summary { cursor: pointer; color: var(--muted); padding: 12px 0; font-size: 14px; font-weight: 600 }
.states { display: flex; flex-wrap: wrap; gap: 8px; padding-bottom: 12px }
.states .btn { flex: 1 0 auto; font-size: 13px; padding-inline: 12px }
</style>
