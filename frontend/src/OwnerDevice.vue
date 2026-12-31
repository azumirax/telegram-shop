<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { KeyRound, ShieldCheck } from '@lucide/vue'
import { ApiError, request } from './api'
import { digits } from './model'
import { createPasskey, passkey } from './webauthn'

type Status = 'empty' | 'active' | 'pending'
type Step = Status | 'create' | 'prove' | 'check' | 'verified' | 'unknown'
type Action = 'status' | 'start' | 'register' | 'prove' | 'cancel' | 'test' | 'check'
type Challenge<T> = { publicKey: T; expires_in: number }
const props = defineProps<{ csrf: string }>()
const emit = defineEmits<{ close: []; unauthorized: [] }>()
const supported = window.isSecureContext && !!window.PublicKeyCredential &&
  !!navigator.credentials?.create && !!navigator.credentials?.get
const step = ref<Step>('unknown'), busy = ref(false), error = ref(''), left = ref(0)
const password = ref<HTMLInputElement>(), code = ref<HTMLElement>(), showing = ref(false)
const controller = new AbortController()
const signal = controller.signal
let creation: PublicKeyCredentialCreationOptionsJSON | undefined
let assertion: PublicKeyCredentialRequestOptionsJSON | undefined
let deadline = 0, timer = 0

function clear() {
  window.clearInterval(timer)
  left.value = deadline = 0
  creation = assertion = undefined
  if (password.value) password.value.value = ''
  if (code.value) code.value.textContent = ''
  showing.value = false
}
function tick() {
  if (!deadline) return
  left.value = Math.max(0, Math.ceil((deadline - Date.now()) / 1000))
  if (!left.value) {
    clear()
    step.value = 'unknown'
    error.value = 'مهلت تایید تموم شد. اول نتیجه رو بررسی کنین.'
  }
}
function count(started: number, seconds: number, max: number) {
  if (!Number.isSafeInteger(seconds) || seconds < 1 || seconds > max) throw new Error()
  deadline = started + seconds * 1000
  timer = window.setInterval(tick, 250)
  tick()
}
function failure(action: Action, cause: unknown) {
  clear()
  step.value = 'unknown'
  const status = cause instanceof ApiError ? cause.status : 0
  if (status === 401) {
    error.value = 'برای ادامه دوباره وارد پنل بشین.'
    emit('unauthorized')
  } else if (action === 'start' && status === 403) {
    step.value = 'empty'
    error.value = 'رمز یا مجوز حساب مالک تایید نشد.'
  } else {
    error.value = status === 403 ? 'درخواست تایید نشد. حساب مالک و دستگاه رو بررسی کنین.' :
      status === 409 ? 'وضعیت ثبت عوض شده یا مهلت تموم شده. نتیجه رو بررسی کنین.' :
      status === 429 ? 'تعداد تلاش‌ها زیاده. کمی بعد امتحان کنین.' :
      status === 503 ? 'سرویس تایید در دسترس نیست. قبل از تلاش دوباره وضعیت رو بررسی کنین.' :
      'نتیجه مشخص نیست. قبل از ساخت کلید تازه وضعیت همین درخواست رو بررسی کنین.'
  }
}

async function run(action: Action) {
  if (busy.value || signal.aborted) return
  busy.value = true
  error.value = ''
  const body: Record<string, unknown> = { action }
  try {
    if (action === 'start') {
      if (!password.value?.value) { error.value = 'رمز حساب مالک رو وارد کنین.'; return }
      body.password = password.value.value
      password.value.value = ''
    } else if (action === 'register' || action === 'prove' || action === 'check') {
      // Keep the system prompt directly inside the tap handler on Safari.
      tick()
      if (!deadline) return
      try {
        if (action === 'register' && creation) body.credential = await createPasskey(creation, signal)
        else if (assertion) body.assertion = await passkey(assertion, signal)
        else throw new Error()
      } catch {
        if (deadline && !signal.aborted) error.value = 'تایید دستگاه انجام نشد. با مرورگر اصلی دستگاه دوباره امتحان کنین.'
        return
      }
      tick()
      if (signal.aborted || !deadline) return
    }
    const started = Date.now()
    const send = <T,>() => request<T>('owner/device', body, props.csrf, signal)
    if (action === 'start') {
      const res = await send<Challenge<PublicKeyCredentialCreationOptionsJSON>>()
      if (signal.aborted) return
      clear()
      creation = res.publicKey
      step.value = 'create'
      count(started, res.expires_in, 90)
    } else if (action === 'register' || action === 'test') {
      const res = await send<Challenge<PublicKeyCredentialRequestOptionsJSON>>()
      if (signal.aborted) return
      clear()
      assertion = res.publicKey
      step.value = action === 'register' ? 'prove' : 'check'
      count(started, res.expires_in, 90)
    } else if (action === 'prove') {
      const res = await send<{ code: string; expires_in: number }>()
      if (signal.aborted) return
      clear()
      if (!code.value || typeof res.code !== 'string' || !/^[0-9]{12}$/.test(res.code)) throw new Error()
      step.value = 'pending'
      code.value.hidden = document.hidden
      code.value.textContent = res.code
      showing.value = true
      count(started, res.expires_in, 300)
    } else {
      const res = await send<{ state: Status | 'verified'; expires_in?: number }>()
      if (signal.aborted) return
      if (action === 'check' ? res.state !== 'verified' : !['empty', 'pending', 'active'].includes(res.state)) throw new Error()
      const keep = action === 'status' && res.state === 'pending' && showing.value
      if (!keep) clear()
      step.value = res.state
      if (!keep && res.state === 'pending' && res.expires_in) count(started, res.expires_in, 300)
    }
  } catch (e) {
    if (!signal.aborted) failure(action, e)
  } finally {
    busy.value = false
  }
}
function hide() {
  if (code.value) code.value.hidden = document.hidden
  tick()
}
function restore(event: PageTransitionEvent) {
  // Safari may restore the page with the old session and an aborted request.
  if (event.persisted) window.location.reload()
}
function leave() {
  controller.abort()
  clear()
}
onMounted(() => {
  document.addEventListener('visibilitychange', hide)
  window.addEventListener('pagehide', leave)
  window.addEventListener('pageshow', restore)
  void run('status')
})
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', hide)
  window.removeEventListener('pagehide', leave)
  window.removeEventListener('pageshow', restore)
  leave()
})
</script>

<template>
  <div class="mx-auto max-w-2xl">
    <div class="split flex-wrap gap-2 mb-5">
      <h1>امنیت حساب</h1>
      <button class="btn white" @click="emit('close')">بازگشت به مدیریت فروش</button>
    </div>
    <section class="panel grid gap-4" :aria-busy="busy">
      <div class="split flex-wrap gap-2">
        <h2>کلید ورود مالک <bdi>(Passkey)</bdi></h2>
        <span v-if="left" class="pill">{{ digits(left) }} ثانیه فرصت دارین</span>
      </div>
      <p v-if="error" role="alert" class="warning">{{ error }}</p>
      <p v-if="!supported" class="warning">ساخت کلید در این مرورگر در دسترس نیست. پنل رو روی دامنه امن خودش در مرورگر اصلی دستگاه باز کنین.</p>
      <template v-if="step === 'empty'">
        <p>هنوز کلیدی ثبت نشده. نشانی پنل رو بررسی کنین و کنسول خصوصی سرور آزمایشی رو آماده داشته باشین.</p>
        <p class="hint">ثبت کلید، فروش یا پرداخت رو فعال نمی‌کنه.</p>
        <form v-if="supported" class="grid gap-4" @submit.prevent="run('start')">
          <label>رمز حساب مالک
            <input ref="password" class="field mt-1 text-base" :disabled="busy" type="password" dir="ltr" maxlength="128" required autocomplete="current-password">
          </label>
          <button class="btn" :disabled="busy">ورود دوباره با حساب مالک</button>
        </form>
      </template>
      <template v-else-if="step === 'create'">
        <p>در پنجره خود دستگاه با تشخیص چهره، اثر انگشت یا قفل دستگاه ادامه بدین. اطلاعات قفل دستگاه به استارینو نمی‌رسه.</p>
        <button class="btn" :disabled="busy" @click="run('register')"><KeyRound />ساخت کلید روی این دستگاه</button>
      </template>
      <template v-else-if="step === 'prove'">
        <p>همون کلیدی رو انتخاب کنین که الان برای استارینو ساختین. تا تایید در کنسول خصوصی، کلید غیرفعاله.</p>
        <button class="btn" :disabled="busy" @click="run('prove')"><ShieldCheck />امتحان کلید جدید</button>
      </template>
      <template v-else-if="step === 'pending'">
        <h3>ثبت رو در کنسول تموم کنین</h3>
        <p v-if="showing">این ۱۲ رقم رو فقط در ابزار ثبت مالک در کنسول خصوصی سرور آزمایش وارد کنین. کد رو برای کسی نفرستین. با ورود کد چیزی در کنسول نمایش داده نمی‌شه.</p>
        <p v-else>کد دوباره نمایش داده نمی‌شه. اگه هنوز در کنسول تایید نکردین و کد رو ندارین، ثبت رو لغو کنین.</p>
      </template>
      <template v-else-if="step === 'active'">
        <h3>کلید ورود ثبت شده</h3>
        <p>برای جایگزینی یا لغو کلید گم‌شده از مسیر خصوصی بازیابی مالک استفاده کنین. آزمون کلید هیچ تنظیمی رو عوض نمی‌کنه.</p>
        <button v-if="supported" class="btn" :disabled="busy" @click="run('test')">آزمون کلید ثبت‌شده</button>
      </template>
      <template v-else-if="step === 'check'">
        <p>با کلید ثبت‌شده دسترسی خودتون رو بررسی کنین. هیچ پرداختی انجام نمی‌شه.</p>
        <button class="btn" :disabled="busy" @click="run('check')"><KeyRound />تایید با کلید عبور</button>
      </template>
      <template v-else-if="step === 'verified'">
        <p class="success" role="status"><ShieldCheck />تایید با کلید موفق بود</p>
        <p>هیچ تغییری ثبت نشد. از این به بعد هر تغییر حساس رو جداگانه با کلید عبور تایید می‌کنین.</p>
      </template>
      <bdi v-show="showing" ref="code" dir="ltr" class="bg-pale rounded-xl p-3 text-center text-xl tracking-wider font-mono text-brand"></bdi>
      <p v-if="step === 'pending'" class="hint">بعد از تایید در کنسول، وضعیت رو بررسی کنین. برای امنیت حسابتون باید دوباره وارد پنل بشین.</p>
      <button v-if="step === 'pending' || step === 'unknown'" class="btn" :disabled="busy" @click="run('status')">بررسی وضعیت ثبت</button>
      <button v-if="['pending','create','prove'].includes(step)" class="btn white" :disabled="busy" @click="run('cancel')">لغو ثبت</button>
    </section>
  </div>
</template>
