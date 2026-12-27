<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { request } from './api'
import TonWallets from './TonWallets.vue'
import { stamp } from './business'
import { denied, failureText } from './ton'

const props = defineProps<{ csrf: string }>()
const emit = defineEmits<{ unauthorized: [] }>()
const pending = defineModel<boolean>('pending', { required: true })
const messages = {
  jump: 'قیمت نسبت به دفعه قبل خیلی عوض شده. قبل از هر تصمیمی بررسیش کنین.',
  idle: 'هنوز بررسی نکردیم. «بررسی اتصال» رو بزنین.',
  ok: 'قیمت مرجع رو گرفتیم. زمان آخرین معامله مشخص نیست.',
  expired: 'مهلت نمایش نرخ تموم شده. اتصال رو بررسی کنین.',
  unavailable: 'پاسخ معتبر نگرفتیم. کمی بعد دوباره امتحان کنین.',
  temporary: 'فعلا ارتباط برقرار نشد. بعد از زمان انتظار دوباره امتحان کنین.',
  rate_limited: 'تعداد درخواست‌ها زیاد شده. بعد از زمان انتظار دوباره امتحان کنین.',
  refreshing: 'داریم اتصال رو بررسی می‌کنیم.',
}
interface Health {
  status: keyof typeof messages
  available: boolean
  price: string | null
  received_at: string | null
  retry_not_before: string | null
}
const wallets = ref(false)
const status = ref<Health>(), error = ref('')
async function check(live = false) {
  if (pending.value) return
  pending.value = true
  error.value = ''
  status.value = undefined
  try {
    status.value = await request<Health>('ton/status', live ? {} : undefined, props.csrf)
  } catch (e) {
    error.value = failureText(e)
    pending.value = false
    if (denied(e)) emit('unauthorized')
  } finally {
    pending.value = false
  }
}
onMounted(() => check())
</script>

<template>
  <TonWallets v-if="wallets" :csrf="csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" @close="wallets = false" />
  <section v-else class="panel">
    <div class="split flex-wrap"><h2>کیف پول اختصاصی V5R1</h2><span class="pill neutral">ارسال خودکار خاموشه</span></div>
    <p class="mt-3">خریدها آزمایشی‌ان. کلید کیف توی ربات نیست. پول نفرستین.</p>
    <p class="warning mt-3">کلید خصوصی یا عبارت بازیابی رو توی پنل یا ربات وارد نکنین.</p>
    <button class="btn mt-4" :disabled="pending" @click="wallets = true">کیف‌های TON</button>
  </section>
  <section v-if="!wallets" class="panel mt-4">
    <h2>قیمت مرجع تتر از سواپ‌ولت</h2>
    <p>قیمت تتر رو خودکار می‌گیریم. فاصله دریافت رو توی تنظیمات قیمت عوض کنین. قیمت TON رو از اینجا نمی‌گیریم.</p>
    <p v-if="pending" role="status" class="mt-3">داریم بررسی می‌کنیم…</p>
    <div v-else-if="status" class="mt-4">
      <p role="status" :class="status.available ? 'success' : 'warning'">{{ messages[status.status] }}</p>
      <div v-if="status.received_at" class="detail flex-wrap"><span>آخرین دریافت موفق به وقت تهران</span><b>{{ stamp(status.received_at) }}</b></div>
      <div v-if="status.price" class="detail flex-wrap"><span>{{ status.available ? 'آخرین قیمت مرجع هر تتر' : 'قیمت قبلی، فقط برای بررسی' }}</span><b><bdi dir="ltr">{{ status.price }}</bdi> تومان</b></div>
      <div v-if="status.retry_not_before" class="detail flex-wrap"><span>تلاش بعدی از</span><b>{{ stamp(status.retry_not_before) }}</b></div>
    </div>
    <p v-else-if="error" class="warning mt-4" role="alert">{{ error }}</p>
    <p class="hint mt-3">زمان معامله و مقدار قابل خرید معلوم نیست. این قیمت فقط برای نمایشه.</p>
    <button class="btn mt-4" :disabled="pending" @click="check(true)">بررسی اتصال</button>
  </section>
</template>
