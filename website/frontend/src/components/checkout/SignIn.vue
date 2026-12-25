<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { ArrowLeft, ArrowRight, Check, ChevronLeft, KeyRound, Smartphone, UserRound } from '@lucide/vue'
import { api, connected, problem } from '../../localApi'
import { normalize } from '../../catalog'
import { customer, enter, issue, mobileDigits, requestCode, sampleMobile, session, verify } from '../../session'

const props = defineProps<{ page: string }>()
const pending = ref(false)
const error = ref('')
const mobile = ref('')
const code = ref('')
const first = ref('')
const last = ref('')
const now = ref(Date.now())
const clock = setInterval(() => { now.value = Date.now() }, 1000)
onUnmounted(() => clearInterval(clock))
watch(() => props.page, () => { code.value = error.value = mobile.value = '' })
const otp = computed(() => session.challenge)
const elapsed = computed(() => Math.max(0, Math.floor((now.value - (otp.value?.issued ?? 0)) / 1000)))
const valid = computed(() => otp.value && otp.value.attempts < 5 && elapsed.value < 120)

async function login() {
  if (pending.value) return
  const digits = mobileDigits(mobile.value)
  if (mobile.value !== sampleMobile && !digits) {
    error.value = 'شماره موبایل ایران را با ۰۹ یا ‎+۹۸۹ وارد کنید یا شماره نمونه را انتخاب کنید.'
    return
  }
  pending.value = true
  try {
    error.value = await requestCode(digits)
    if (!error.value && props.page === 'login') location.replace('#/otp')
  } finally {
    pending.value = false
  }
}

function replacePage(event: MouseEvent) {
  const link = event.currentTarget as HTMLAnchorElement
  location.replace(link.hash)
}

async function check() {
  if (!otp.value || pending.value) return
  pending.value = true
  error.value = await verify(code.value)
  pending.value = false
  if (!error.value) enter()
}

async function resend() {
  if (!otp.value) return
  error.value = connected ? await requestCode() : issue(otp.value.account, otp.value.mobile)
  if (!error.value) code.value = ''
}

async function profile() {
  const name = /^[\p{L}][\p{L}\p{M}\u200c .'-]*\p{L}$/u
  if (!name.test(first.value.trim()) || !name.test(last.value.trim())) {
    error.value = 'نام و نام خانوادگی را هر کدام با دست‌کم دو حرف وارد کنید.'
    return
  }
  if (!customer.value || pending.value) return
  if (connected) {
    pending.value = true
    try { await api('profile',{first: first.value.trim(), last: last.value.trim()}) }
    catch (e) { error.value = problem(e); return }
    finally { pending.value = false }
  }
  customer.value.first = first.value.trim()
  customer.value.last = last.value.trim()
  enter()
}
</script>

<template>
  <div class="co-card access">
    <a v-if="page !== 'profile'" class="co-link back" @click.prevent="replacePage" :href="page === 'otp' ? '#/login' :
      session.checkout && session.draft ? '#/' + session.draft.product : '#/'">
      <ArrowRight :size="17" /> بازگشت
    </a>
    <span class="co-icon">
      <Smartphone v-if="page === 'login'" /><KeyRound v-else-if="page === 'otp'" /><UserRound v-else />
    </span>
    <form v-if="page === 'login'" @submit.prevent="login">
      <h1>ورود یا ثبت‌نام</h1>
      <p>شماره موبایل برای ورود و پیگیری سفارش‌هاست. فقط با درخواست شما کد صادر می‌شود.</p>
      <div class="field">
        <label for="mobile">شماره موبایل</label>
        <input id="mobile" v-model="mobile" type="tel" dir="ltr" placeholder="09•• ••• ••••" maxlength="22"
          autocomplete="off" :aria-invalid="!!error" @input="error = ''" />
      </div>
      <button class="co-link example" type="button" @click="mobile = sampleMobile; error = ''">
        استفاده از شماره نمونه <ChevronLeft :size="16" />
      </button>
      <p v-if="error" class="co-error" role="alert">{{ error }}</p>
      <button class="btn" :disabled="pending">دریافت کد آزمایشی <ArrowLeft :size="18" /></button>
      <p class="hint">پیامکی ارسال نمی‌شود. شماره واقعی وارد نکنید.</p>
      <a v-if="session.challenge && elapsed < 120" href="#/otp" class="co-link" @click.prevent="replacePage">بازگشت به کد قبلی</a>
    </form>

    <form v-else-if="page === 'otp' && otp" @submit.prevent="check">
      <h1>تأیید شماره موبایل</h1>
      <p>کد شش‌رقمی شماره <bdi dir="ltr">{{ otp.mobile }}</bdi> را وارد کنید.</p>
      <a href="#/login" class="co-link" @click.prevent="replacePage">ویرایش شماره</a>
      <div class="field">
        <label for="code">کد تأیید</label>
        <input id="code" v-model="code" dir="ltr" inputmode="numeric" maxlength="6" autocomplete="off"
          placeholder="••••••" :aria-invalid="!!error" @input="error = ''" />
      </div>
      <button v-if="valid" type="button" class="co-sample" @click="code = otp.code; error = ''">
        <span>کد نمونه <bdi dir="ltr">{{ otp.code }}</bdi></span>
        <span>{{ normalize(code) === otp.code ? 'وارد شد' : 'درج کد' }}</span>
      </button>
      <p v-else-if="!error" class="co-error" role="alert">این کد دیگر معتبر نیست. کد تازه بگیرید.</p>
      <p v-if="error" class="co-error" role="alert">{{ error }}</p>
      <button class="btn" :disabled="!valid || pending">تأیید و ادامه <ArrowLeft :size="18" /></button>
      <button type="button" class="co-link resend" :disabled="elapsed < 60" @click="resend">
        {{ elapsed >= 60 ? 'دریافت دوباره کد' : 'درخواست دوباره تا ' + (60 - elapsed).toLocaleString('fa-IR') + ' ثانیه دیگر' }}
      </button>
    </form>

    <form v-else-if="page === 'profile'" @submit.prevent="profile">
      <h1>تکمیل مشخصات</h1>
      <p>این اطلاعات را فقط در اولین ورود می‌پرسیم. اینجا از نام ساختگی استفاده کنید.</p>
      <div class="field">
        <label for="first">نام</label>
        <input id="first" v-model="first" autocomplete="off" maxlength="40" @input="error = ''" />
      </div>
      <div class="field">
        <label for="last">نام خانوادگی</label>
        <input id="last" v-model="last" autocomplete="off" maxlength="60" @input="error = ''" />
      </div>
      <button type="button" class="co-link example" @click="first = 'آوا'; last = 'نمونه'; error = ''">
        تکمیل با نام نمونه <Check :size="16" />
      </button>
      <p v-if="error" class="co-error" role="alert">{{ error }}</p>
      <button class="btn" :disabled="pending">ادامه <ArrowLeft :size="18" /></button>
      <a href="#/login" class="co-link resend" @click.prevent="replacePage">ویرایش شماره</a>
    </form>
  </div>
</template>

<style scoped>
.access { max-width: 448px; margin: 0 auto; text-align: center; position: relative }
.back { position: absolute; top: 22px; right: 24px }
.access .co-icon { margin: 0 auto 16px }
.field { text-align: right; margin-top: 20px }
label { display: block; margin-bottom: 8px; font-weight: 650; font-size: 14px }
input {
  width: 100%; border: 1px solid #d6d8e5; border-radius: 12px; background: #fff;
  padding: 12px 16px; min-height: 52px; font: inherit; color: var(--ink)
}
input::placeholder { color: #85869e }
input:focus { outline: 3px solid #6546ed20; border-color: var(--brand) }
input[aria-invalid=true] { border-color: #c24751 }
input[dir=ltr] { font-size: 18px; font-variant-numeric: tabular-nums; letter-spacing: .08em }
#code { font-size: 22px; text-align: center; letter-spacing: .45em; padding-left: calc(16px + .45em) }
.example { display: flex; margin-top: 4px; margin-left: auto }
.access .btn { margin: 18px 0 0; width: 100% }
.resend { margin-top: 8px }
.access .hint { margin: 14px 0 0; font-size: 13px }
.co-sample {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--brand);
  background: var(--tint); width: 100%; padding: 10px 16px; border-radius: 12px; margin-top: 10px;
  font-size: 14px; border: 0; font-weight: 650
}
.co-sample bdi { letter-spacing: .12em; padding-right: 4px; font-size: 17px }
</style>
