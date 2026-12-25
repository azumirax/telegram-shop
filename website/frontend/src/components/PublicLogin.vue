<script setup lang="ts">
import { ref } from 'vue'
import { ArrowLeft, ArrowRight, Smartphone } from '@lucide/vue'
import { backPath } from '../live'

const attempted = ref(false)
const back = backPath()
</script>
<template>
  <section class="wrap login-page">
    <div class="access">
      <a :href="back" class="text-link back"><ArrowRight :size="17" /> بازگشت</a>
      <span class="icon"><Smartphone /></span>
      <h1>ورود یا ثبت‌نام</h1>
      <p>شماره موبایل برای ورود و پیگیری سفارش‌هاست. فقط با درخواست شما کد صادر می‌شود.</p>
      <form autocomplete="off" novalidate @submit.prevent="attempted = true">
        <label for="mobile">شماره موبایل ایران</label>
        <input id="mobile" type="tel" dir="ltr" placeholder="09•• ••• ••••" maxlength="22"
          autocomplete="off" aria-describedby="login-status" @input="attempted = false" />
        <p v-if="attempted" id="login-status" role="alert">فعلاً سامانه احراز هویت شماره تلفن فعال نیست.</p>
        <button type="submit" class="btn">دریافت کد تأیید <ArrowLeft :size="18" /></button>
      </form>
      <p class="hint">تا فعال شدن سرویس، شماره شما ارسال یا ذخیره نمی‌شود.</p>
    </div>
  </section>
</template>
<style scoped>
.login-page { min-height: 65vh; padding-block: clamp(28px, 5vw, 64px) }
.access {
  position: relative; max-width: 448px; margin: auto; padding: clamp(22px, 4vw, 36px);
  text-align: center; background: white; border-radius: 24px; border: 1px solid var(--line);
  box-shadow: 0 12px 42px #20205208
}
.back { position: absolute; top: 22px; right: 24px; font-size: 14px }
.icon { display: grid; place-items: center; width: 52px; height: 52px; border-radius: 18px; background: var(--tint); color: var(--brand); margin: 0 auto 16px }
h1 { font-size: clamp(21px, 3vw, 25px) }
p { color: var(--muted); font-size: 14px; line-height: 1.95; margin-top: 10px }
label { display: block; text-align: right; margin: 20px 0 8px; font-weight: 650; font-size: 14px }
input { width: 100%; border: 1px solid #d6d8e5; border-radius: 12px; padding: 12px 16px; min-height: 52px; font-size: 18px; letter-spacing: .08em }
.btn { width: 100%; margin-top: 18px }
.hint { font-size: 13px }
[role=alert] { text-align: right; color: #a2283b; font-weight: 650 }
</style>
