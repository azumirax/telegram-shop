<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { ArrowLeft, ChevronUp, CircleAlert, Headset, Menu, SearchX, Send, UserRound, Wrench, X } from '@lucide/vue'
import Home from './components/Home.vue'
import ProductPage from './components/ProductPage.vue'
import InfoPage from './components/InfoPage.vue'

import { labels } from './catalog'
import { display } from './display'
import {
  infoTitles, phone, accountPages, accountLink, loggedIn,
  Checkout, copy, path, readPath, setTitle, tracking,
} from './storefront'
import logo from './assets/brand.svg?inline'

const nav = { '': 'صفحه اصلی', services: 'خدمات', prices: 'قیمت‌ها', guide: 'راهنمای خرید', about: 'درباره ما', contact: 'تماس با ما' }
const statusPages = {
  error: { icon: CircleAlert, title: 'دریافت اطلاعات ممکن نشد', text: 'اتصال خود را بررسی کنید و دوباره به صفحه خدمات بروید.' },
  maintenance: { icon: Wrench, title: 'فروشگاه در حال به‌روزرسانی است', text: 'لطفاً کمی بعد دوباره سر بزنید. برای پیگیری سفارش با پشتیبانی در تماس باشید.' },
  missing: { icon: SearchX, title: 'این صفحه پیدا نشد', text: 'نشانی را بررسی کنید یا از فهرست خدمات شروع کنید.' },
}
const titles: Record<string, string> = { ...nav, ...infoTitles, ...labels, ...accountPages }
function readRoute() {
  const key = readPath()
  return Object.hasOwn(titles, key) || Object.hasOwn(statusPages, key) ? key : 'missing'
}
const page = ref(readRoute())
const status = computed(() => statusPages[page.value as keyof typeof statusPages])
const open = ref(false)
const toggle = ref<HTMLButtonElement>()
const main = ref<HTMLElement>()
const footerColumns = ref<HTMLElement>()
function closeMenu() {
  if (open.value) {
    open.value = false
    toggle.value?.focus()
  }
}
function scrollTop() {
  main.value?.focus({ preventScroll: true })
  window.scrollTo(0, 0)
}
function navigate() {
  open.value = false
  page.value = readRoute()
  setTitle(status.value?.title || titles[page.value])
  nextTick(scrollTop)
}
function activate(event: MouseEvent) {
  const link = (event.target as Element).closest('a')
  if (!link) return
  open.value = false
  if (link.hash && link.hash === location.hash) scrollTop()
}
onMounted(() => {
  // Keep the issuer's original HTML available before Vue starts and without JS.
  const seal = document.getElementById('trust-seal')
  if (seal && footerColumns.value) {
    footerColumns.value.append(seal)
    const image = seal.querySelector('img')!
    const update = () => seal.classList.toggle('loaded', image.naturalWidth > 0)
    image.addEventListener('load', update)
    image.addEventListener('error', update)
    update()
  }
  window.addEventListener('hashchange', navigate)
  navigate()
})
onUnmounted(() => window.removeEventListener('hashchange', navigate))
</script>

<template>
  <div class="site" @click="activate" @keydown.esc="closeMenu">
    <a href="#content" class="skip" @click.prevent="scrollTop">رفتن به محتوای اصلی</a>
    <header class="top">
      <div class="wrap bar">
        <button ref="toggle" class="bare hamburger" aria-controls="nav" :aria-expanded="open"
          :aria-label="open ? 'بستن فهرست' : 'باز کردن فهرست'" @click="open = !open">
          <X v-if="open" /><Menu v-else />
        </button>
        <a class="brand" :href="path('')"><img :src="logo" width="134" height="44" :alt="display.brand"></a>
        <nav id="nav" aria-label="فهرست اصلی" :class="{ open }">
          <a v-for="(title, key) in nav" :key="key" :href="path(key)"
            :aria-current="page === key ? 'page' : undefined">{{ title }}</a>
        </nav>
        <div class="actions">
          <a class="bare support" :href="display.supportUrl" target="_blank" rel="noopener noreferrer" aria-label="پشتیبانی در تلگرام" title="پشتیبانی در تلگرام"><Headset :size="22" /></a>
          <a class="btn login" :href="path(loggedIn() ? 'account' : 'login')" @click="accountLink">
            <UserRound :size="19" /> {{ loggedIn() ? 'حساب کاربری' : 'ورود / ثبت‌نام' }}
          </a>
        </div>
      </div>
    </header>
    <main ref="main" id="content" tabindex="-1" @click="open = false" @focusin="open = false">
      <Home v-if="!page || page === 'services'" :services-only="!!page" />
      <ProductPage v-else-if="page === 'stars' || page === 'premium' || page === 'prices'" :key="page" :page="page" />
      <InfoPage v-else-if="Object.hasOwn(infoTitles, page)" :phone="phone()" :page="page" />
      <Checkout v-else-if="Object.hasOwn(accountPages, page)" :key="page" :page="page" />
      <section v-else class="wrap fallback">
        <component :is="status.icon" :size="48" />
        <h1>{{ status.title }}</h1>
        <p>{{ status.text }}</p>
        <a :href="path('services')" class="btn">مشاهده خدمات <ArrowLeft :size="18" /></a>
        <a :href="path('contact')" class="btn secondary">تماس با ما</a>
      </section>
    </main>
    <footer class="foot">
      <div class="wrap">
        <div class="columns" ref="footerColumns">
          <div>
            <a class="brand" :href="path('')"><img :src="logo" width="134" height="44" :alt="display.brand"></a>
            <p>فروشگاه مستقل استارز و پرمیوم تلگرام<br>از سال ۲۰۲۴ میلادی</p>
            <div class="social">
              <a :href="display.supportUrl" target="_blank" rel="noopener noreferrer"><Headset :size="18" /> پشتیبانی</a>
              <a :href="display.channelUrl" target="_blank" rel="noopener noreferrer"><Send :size="17" /> کانال رسمی</a>
            </div>
          </div>
          <div>
            <h2>فروشگاه</h2>
            <a :href="path('stars')">خرید استارز</a>
            <a :href="path('premium')">خرید پرمیوم</a>
            <a :href="path('prices')">لیست قیمت‌ها</a>
            <a :href="path(tracking)" @click="accountLink">پیگیری سفارش</a>
          </div>
          <div>
            <h2>{{ display.brand }}</h2>
            <a v-for="key in ['about','contact','guide','faq']" :key="key" :href="path(key)">{{ infoTitles[key] }}</a>
          </div>
          <div>
            <h2>شرایط خرید</h2>
            <a v-for="key in ['terms','privacy','delivery','refunds']" :key="key" :href="path(key)">{{ infoTitles[key] }}</a>
          </div>
        </div>
        <div class="footline">
          <span>{{ copy.footer }}</span>
          <button class="bare" aria-label="بازگشت به بالای صفحه" @click="scrollTop"><ChevronUp :size="20" /></button>
        </div>
      </div>
    </footer>
  </div>
</template>
