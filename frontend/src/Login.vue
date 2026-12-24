<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { ArrowLeft, CircleAlert, Eye, EyeOff, KeyRound, ShieldCheck, Timer, UserRound } from '@lucide/vue'
import { api, ApiError, errorMessage } from './api'
import type { Session } from './model'

defineProps<{ expired: boolean }>()
const emit = defineEmits<{ signedIn: [Session] }>()
const username = ref('')
const password = ref<HTMLInputElement>()
const show = ref(false)
const loading = ref(false)
const failure = ref('')
const seconds = ref(0)
let timer: number | undefined
const pad = (n: number) => n.toLocaleString('fa-IR', { minimumIntegerDigits: 2, useGrouping: false })
const countdown = computed(() => pad(Math.floor(seconds.value / 60)) + ':' + pad(seconds.value % 60))

function pause(duration: number) {
  const end = Date.now() + duration * 1000
  seconds.value = duration
  timer = window.setInterval(() => {
    seconds.value = Math.max(0, Math.ceil((end - Date.now()) / 1000))
    if (!seconds.value) {
      clearInterval(timer)
      failure.value = ''
    }
  }, 1000)
}
onUnmounted(() => clearInterval(timer))

async function login() {
  if (loading.value || seconds.value || !password.value) return
  loading.value = true
  show.value = false
  failure.value = ''
  try {
    const result = api.login(username.value.trim(), password.value.value)
    password.value.value = ''
    emit('signedIn', await result)
  } catch (error) {
    failure.value = errorMessage(error)
    if (error instanceof ApiError && error.status === 429) pause(error.retryAfter || 60)
    else password.value.focus()
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <main class="login">
    <div class="box">
      <form @submit.prevent="login">
        <div class="flex items-center gap-3">
          <img src="./assets/mark.svg" alt="" width="56" height="56">
          <strong class="text-xl">پنل مدیریت فروشگاه</strong>
        </div>
        <h1>ورود به پنل</h1>
        <p v-if="failure" role="alert" :class="seconds ? 'waiting' : 'failure'">
          <Timer v-if="seconds" /><CircleAlert v-else />{{ failure }}
        </p>
        <p v-else>{{ expired ? 'برای ادامه دوباره وارد شوید.' : 'برای مدیریت فروشگاه وارد حساب خود شوید.' }}</p>
        <label for="username">نام کاربری</label>
        <div class="login-field">
          <UserRound />
          <input id="username" v-model="username" dir="auto" name="username" maxlength="64" autocomplete="username"
            required placeholder="نام کاربری خود را وارد کنید" autocapitalize="none" spellcheck="false">
        </div>
        <label for="password">رمز عبور</label>
        <div class="login-field">
          <KeyRound />
          <input id="password" ref="password" dir="auto" :type="show ? 'text' : 'password'"
            maxlength="128" autocomplete="current-password" required placeholder="رمز عبور را وارد کنید">
          <button type="button" :aria-label="show ? 'پنهان کردن رمز' : 'نمایش رمز'" @click="show = !show">
            <Eye v-if="show" /><EyeOff v-else />
          </button>
        </div>
        <button class="btn w-full mt-7" :disabled="loading || !!seconds">
          <template v-if="seconds">تا تلاش بعدی <bdi>{{ countdown }}</bdi> <Timer /></template>
          <template v-else>{{ loading ? 'در حال ورود…' : 'ورود به پنل' }} <ArrowLeft /></template>
        </button>
        <div class="flex items-center justify-center gap-2 mt-6 text-sm text-muted">
          <ShieldCheck /> ویژهٔ مالک و مدیر فروشگاه
        </div>
      </form>
      <div class="sky" aria-hidden="true"></div>
    </div>
  </main>
</template>

<style scoped>
.login { background: #f1f5f2; display: grid; place-items: center; min-height: 100dvh; padding: 32px; }
.box { background: white; display: flex; overflow: hidden; width: min(100%, 1060px);
  min-height: 656px; border-radius: 28px; border: 1px solid #d8e5df; box-shadow: 0 20px 64px #0b37300b; }
.sky { flex: 1; background: #075e56 url(./assets/flight.svg) center top / 120% auto no-repeat; }
form { width: min(62%, 522px); padding: 48px clamp(32px,5.6vw,72px); align-self: center; }
h1 { margin-top: 36px; font-size: 30px; }
p { font-size: 16px; margin-top: 3px; }
.failure, .waiting { display: flex; align-items: center; gap: 8px; border-radius: 12px; margin-top: 8px;
  padding: 11px 13px; font-size: 14px; color: #a63225; background: #fff0ec; }
.waiting { color: #8a5315; background: #fdf2dd; }
label { display: block; margin: 22px 0 7px; }
.login-field { border-radius: 11px; border: 1px solid #c9d9d4; height: 52px; display: flex;
  align-items: center; gap: 12px; color: #6b817b; padding: 0 14px; }
.login-field:focus-within { border-color: #05746a; box-shadow: 0 0 0 3px #d8f4ee; }
input { flex: 1; min-width: 0; outline: none; color: var(--color-ink); }
input:placeholder-shown { direction: rtl; }
.login-field button { padding: 10px; margin-left: -10px; }
.btn { min-height: 52px; font-size: 17px; }
@media (max-width: 700px) {
  .login { padding: 0; }
  .box { flex-direction: column-reverse; min-height: 100dvh; border: none; border-radius: 0; justify-content: flex-end; }
  .sky { background-size: 100% auto; background-position: 50% 26%; flex: 0 0 clamp(120px,25dvh,210px); }
  form { background: white; border-radius: 24px 24px 0 0; margin-top: -23px; padding: 29px 25px 20px; width: 100%; }
  img { width: 46px; }
  h1 { font-size: 26px; margin-top: 23px; }
  p { font-size: 15px; }
  label { margin-top: 18px; }
}
</style>
