<script setup lang="ts">
import { ArrowLeft, BadgeCheck, Headphones, LockKeyhole, LogOut, Package, UserRound } from '@lucide/vue'
import { fa, labels } from '../../catalog'
import { supportUrl } from '../../info'
import { customer, session, signOut } from '../../session'
import { status } from './status'

defineProps<{ page: string }>()
</script>

<template>
  <div v-if="customer" class="account">
    <nav class="sections" aria-label="منوی حساب">
      <a href="#/account" :aria-current="page === 'account' ? 'page' : undefined">
        <UserRound :size="17" /> حساب کاربری
      </a>
      <a href="#/orders" :aria-current="page === 'orders' ? 'page' : undefined">
        <Package :size="17" /> سفارش‌های من
      </a>
    </nav>
    <div v-if="page === 'account'" class="co-card">
      <div class="co-heading">
        <h1>حساب کاربری</h1>
        <button class="co-link" @click="signOut"><LogOut :size="16" /> خروج</button>
      </div>
      <dl>
        <div><dt>نام</dt><dd>{{ customer.first }}</dd></div>
        <div><dt>نام خانوادگی</dt><dd>{{ customer.last }}</dd></div>
        <div><dt>شناسه مشتری</dt><dd><bdi dir="ltr">{{ customer.id }}</bdi></dd></div>
        <div><dt>شماره موبایل</dt><dd><bdi dir="ltr">{{ customer.mobile }}</bdi></dd></div>
        <div><dt>وضعیت شماره</dt><dd class="confirmed"><BadgeCheck :size="17" /> تأیید آزمایشی</dd></div>
      </dl>
      <div class="locked">
        <button type="button" disabled><LockKeyhole :size="16" /> احراز هویت سطح دوم</button>
        <p>این بخش در آینده فعال می‌شود. فعلاً مدرکی از شما نمی‌خواهیم.</p>
      </div>
      <a href="#/orders" class="btn">مشاهده سفارش‌ها <ArrowLeft :size="17" /></a>
    </div>
    <div v-else class="co-card">
      <div class="co-heading"><h1>سفارش‌های من</h1><a href="#/services" class="co-link">سفارش تازه</a></div>
      <a v-if="session.draft" class="row" href="#/summary" @click="session.checkout = true">
        <span>{{ labels[session.draft.product] }}<small>پیش‌نویس</small></span>
        <span class="co-link">ادامه سفارش <ArrowLeft :size="16" /></span>
      </a>
      <a v-for="item in customer.orders" :key="item.id" class="row" href="#/order" @click="session.selected = item.id">
        <span>{{ labels[item.product] }}<small dir="ltr">{{ item.id }}</small></span>
        <span>{{ fa(item.price) }} تومان<small>{{ status[item.stage] }}</small></span>
        <ArrowLeft :size="16" />
      </a>
      <div v-if="!customer.orders.length && !session.draft" class="empty">
        <span class="co-icon"><Package /></span>
        <p>هنوز سفارشی ثبت نکرده‌اید.</p>
        <a class="btn secondary" href="#/services">مشاهده خدمات</a>
      </div>
    </div>
    <a :href="supportUrl" target="_blank" rel="noopener noreferrer" class="co-link">
      <Headphones :size="17" /> پشتیبانی تلگرام
    </a>
  </div>
</template>

<style scoped>
.account { max-width: 620px; margin: auto }
.sections { display: flex; align-items: center; justify-content: center; gap: 4px; margin-bottom: 20px }
.sections a { display: inline-flex; align-items: center; gap: 8px; padding: 12px 16px; font-size: 14px; font-weight: 650; border-radius: 11px; color: var(--muted) }
.sections a[aria-current] { background: #e9e6ff; color: var(--brand) }
.account .confirmed { display: inline-flex; align-items: center; gap: 6px; color: #106e57 }
.locked { border: 1px solid var(--line); border-radius: 14px; padding: 14px 16px; background: #fafafd }
.locked button { padding: 0; border: 0; color: var(--muted); background: transparent; display: flex; align-items: center; gap: 6px; font-size: 15px; font-weight: 700 }
.locked p { margin: 4px 0 0; font-size: 13px }
.account .btn { margin-top: 20px; width: 100% }
.account>.co-link { display: flex; width: fit-content; margin: 18px auto 0 }
.row { display: flex; align-items: center; gap: 12px; font-weight: 650; font-size: 15px; border-top: 1px solid var(--line); padding: 18px 0 0; margin-top: 18px }
.row:hover { color: var(--brand) }
.row>span:nth-child(2) { margin-right: auto; text-align: left }
.row small { display: block; color: var(--muted); margin-top: 6px; font-weight: 450; text-align: right }
.row>span:nth-child(2) small { text-align: left }
.empty { margin-top: 34px; text-align: center }
.empty .co-icon { margin: auto }
@media(max-width: 460px) {
  .sections a { font-size: 13px; padding: 12px 8px }
  .row { font-size: 13px; gap: 7px }
}
</style>
