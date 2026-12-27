<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { KeyRound, ShieldCheck } from '@lucide/vue'
import ReasonField from './ReasonField.vue'
import { ApiError, request } from './api'
import { latin } from './business'
import { validReason } from './model'
import { number } from './services'

export interface Authorization {
  csrf: string
  path: string
  body: object
  submit: (body: object, signal: AbortSignal) => Promise<void>
}

interface Challenge {
  challenge: string
  publicKey: PublicKeyCredentialRequestOptionsJSON | null
  fallback: boolean
  expires_in: number
}
const props = defineProps<{ intent: Authorization; label: string; askReason?: boolean; pending: boolean; cancelLabel?: string }>()
const emit = defineEmits<{ cancel: []; reload: []; unauthorized: []; saved: [] }>()
const busy = ref(false)
const pending = computed(() => props.pending || busy.value)
const reason = ref(''), error = ref(''), stale = ref(false)
const challenge = shallowRef<Challenge>(), body = shallowRef<object>()
const password = ref<HTMLInputElement>(), code = ref<HTMLInputElement>()
const remaining = ref(0), passkeyFailed = ref(false)
const supported = window.isSecureContext && !!window.PublicKeyCredential && !!navigator.credentials?.get
const fallback = computed(() => challenge.value?.fallback && (passkeyFailed.value || !supported || !challenge.value.publicKey))
const controller = new AbortController()
let clock = 0, deadline = 0

function clearInputs() {
  if (password.value) password.value.value = ''
  if (code.value) code.value.value = ''
}
function clearChallenge() {
  window.clearInterval(clock)
  clearInputs()
  challenge.value = undefined
  body.value = undefined
  passkeyFailed.value = false
}
onBeforeUnmount(() => { controller.abort(); clearChallenge() })
function tick() {
  remaining.value = Math.max(0, Math.ceil((deadline - performance.now()) / 1000))
  if (!remaining.value && !pending.value) {
    clearChallenge()
    error.value = 'مهلت تایید تموم شد. تغییر رو دوباره بررسی کنین.'
  }
}
function failure(e: unknown, writing = false) {
  if (controller.signal.aborted) return
  clearChallenge()
  const status = e instanceof ApiError ? e.status : 0
  if (status === 401) emit('unauthorized')
  stale.value = status === 409 || (writing && (!status || status >= 500))
  error.value = status === 409 ? 'نسخه یا وضعیت سفارش عوض شده. آخرین وضعیت رو بررسی کنین.' :
    status === 403 ? 'تایید پذیرفته نشد. مجوز مالک و روش احراز رو بررسی کنین.' :
    status === 422 ? 'اطلاعات تغییر یا تایید معتبر نیست. مقدارها و واحدها رو بررسی کنین.' :
    status === 429 ? 'تعداد تلاش‌ها زیاده. کمی بعد امتحان کنین.' :
    stale.value ? 'نتیجه تغییر مشخص نیست. قبل از ادامه، وضعیت رو از سرور بگیرین.' :
    'تایید امن در دسترس نیست. اتصال و تنظیم روش احراز رو بررسی کنین.'
}
async function prepare() {
  if (challenge.value || pending.value || stale.value) return
  if (!window.isSecureContext) { error.value = 'برای تایید مالک، پنل رو با اتصال امن باز کنین.'; return }
  if (props.askReason && !validReason(reason.value)) { error.value = 'دلیل تغییر رو با حداکثر ۱۶۰ نویسه بنویسین.'; return }
  busy.value = true
  error.value = ''
  const started = performance.now()
  try {
    body.value = props.askReason ? { ...props.intent.body, reason: reason.value.trim() } : props.intent.body
    const result = await request<Challenge>(props.intent.path + '/challenge', body.value, props.intent.csrf, controller.signal)
    if (controller.signal.aborted) return
    if (!result.challenge || !Number.isSafeInteger(result.expires_in) || result.expires_in <= 0) throw new Error()
    deadline = started + result.expires_in * 1000
    challenge.value = result
    clock = window.setInterval(tick, 250)
  } catch (e) { failure(e) }
  finally { if (!controller.signal.aborted) { busy.value = false; if (challenge.value) tick() } }
}

// Older browsers can use a passkey without the JSON convenience methods.
function decode(s: string) {
  return Uint8Array.from(atob(s.replace(/_/g, '/').replace(/-/g, '+')), c => c.charCodeAt(0))
}
function encode(bytes: ArrayBuffer) {
  return btoa(Array.from(new Uint8Array(bytes), n => String.fromCharCode(n)).join(''))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}
async function passkey(options: PublicKeyCredentialRequestOptionsJSON) {
  const key: PublicKeyCredentialRequestOptions = typeof PublicKeyCredential.parseRequestOptionsFromJSON === 'function'
    ? PublicKeyCredential.parseRequestOptionsFromJSON(options)
    : { challenge: decode(options.challenge), rpId: options.rpId, timeout: options.timeout,
      allowCredentials: options.allowCredentials?.map(c => ({ id: decode(c.id), type: 'public-key' })) }
  key.userVerification = 'required'
  const result = await navigator.credentials.get({ publicKey: key, signal: controller.signal })
  if (!(result instanceof PublicKeyCredential)) throw new Error()
  if (typeof result.toJSON === 'function') return result.toJSON()
  const r = result.response as AuthenticatorAssertionResponse
  return { id: result.id, rawId: encode(result.rawId), type: result.type,
    response: { clientDataJSON: encode(r.clientDataJSON), authenticatorData: encode(r.authenticatorData),
      signature: encode(r.signature), userHandle: r.userHandle ? encode(r.userHandle) : null },
    clientExtensionResults: result.getClientExtensionResults() }
}

async function confirm(backup: boolean) {
  if (pending.value || stale.value || !challenge.value || !body.value) return
  const current = challenge.value
  if (performance.now() >= deadline) { tick(); return }
  busy.value = true
  error.value = ''
  try {
    let proof: object
    if (backup) {
      if (!fallback.value || !password.value?.value || !code.value || !/^\d{6}$/.test(latin(code.value.value))) {
        error.value = 'رمز مالک و کد شش رقمی برنامه لازمه.'
        return
      }
      proof = { challenge: current.challenge, password: password.value.value, code: latin(code.value.value) }
      clearInputs()
    } else {
      if (!supported || !current.publicKey) return
      try { proof = { challenge: current.challenge, assertion: await passkey(current.publicKey) } }
      catch {
        passkeyFailed.value = true
        error.value = 'تایید با کلید عبور انجام نشد.'
        return
      }
    }
    if (controller.signal.aborted || performance.now() >= deadline) return
    // Keep the proof out of component events and reactive state.
    const attempt = props.intent.submit({ ...body.value, proof }, controller.signal)
    clearChallenge()
    await attempt
    if (!controller.signal.aborted) emit('saved')
  } catch (e) { failure(e, true) }
  finally { if (!controller.signal.aborted) { busy.value = false; if (challenge.value) tick() } }
}
</script>
<template>
  <div class="mt-4">
    <p class="hint">این تایید فقط برای همین درخواست و همین نشست یک بار قابل استفاده‌ست.</p>
    <template v-if="askReason && !challenge && !stale">
      <fieldset class="min-w-0" :disabled="pending"><ReasonField v-model="reason" /></fieldset>
      <p class="hint mt-2">رمز، کلید یا اطلاعات خصوصی رو در دلیل تغییر ننویسین.</p>
    </template>
    <template v-if="challenge">
      <div v-if="askReason" class="detail"><span>دلیل تغییر</span><b>{{ reason.trim() }}</b></div>
      <h3>تایید دوباره مالک · {{ number(String(remaining)) }} ثانیه فرصت دارین</h3>
      <p v-if="challenge.publicKey && supported" class="hint mt-2">با کلید عبور همین دستگاه یا دستگاه دیگه تایید کنین.</p>
      <p v-else-if="!fallback" class="warning mt-3">هیچ روش تاییدی در دسترس نیست. تغییر ثبت نمی‌شه.</p>
      <fieldset v-if="fallback" :disabled="pending" @keydown.enter.prevent="confirm(true)" class="min-w-0 grid sm:grid-cols-2 gap-3 mt-4">
        <label>رمز حساب مالک<input ref="password" class="field" type="password" dir="ltr" autocomplete="off" maxlength="128"></label>
        <label>کد برنامه احراز هویت<input ref="code" class="field" type="password" dir="ltr" maxlength="6" inputmode="numeric" autocomplete="one-time-code"></label>
      </fieldset>
    </template>
    <p v-if="error" role="alert" class="warning mt-3">{{ error }}</p>
    <div class="actions">
      <button type="button" v-if="stale" class="btn" :disabled="pending" @click="emit('reload')">گرفتن نسخه تازه</button>
      <button type="button" v-else-if="!challenge" class="btn" :disabled="pending" @click="prepare"><ShieldCheck />{{ label }}</button>
      <template v-else>
        <button type="button" v-if="challenge.publicKey && supported" class="btn" :disabled="pending" @click="confirm(false)">
          <KeyRound />تایید با کلید عبور</button>
        <button type="button" v-if="fallback" class="btn" :disabled="pending" @click="confirm(true)">تایید با رمز و کد برنامه</button>
      </template>
      <button type="button" v-if="!stale" class="btn white" :disabled="pending" @click="emit('cancel')">{{ cancelLabel || 'انصراف' }}</button>
    </div>
  </div>
</template>
