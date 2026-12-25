<script setup lang="ts">
import { ArrowLeft, AtSign, ChevronDown, ChevronLeft, FileCheck2, Info, ListChecks, Sparkles } from '@lucide/vue'
import Art from './Art.vue'
import { lowest, faq, copy, path } from '../storefront'
import { labels, fa } from '../catalog'
import { display } from '../display'

import hero from '../assets/hero.webp'

defineProps<{ servicesOnly: boolean }>()
const products = display.first === 'premium' ? ['premium', 'stars'] as const : ['stars', 'premium'] as const
const featured = faq.length >= 8 ? [faq[0],faq[1],faq[3],faq[7]] : faq.slice(0,4)
const upcoming = [
  ['gift', 'گیفت تلگرام', display.gift],
  ['boost', 'بوست تلگرام', display.boost],
  ['reaction', 'ری‌اکشن استارزی', display.reaction],
] as const
const steps = [
  [ListChecks, 'محصول را انتخاب کنید', 'تعداد استارز یا دوره پرمیوم را مشخص کنید و مبلغ نهایی را ببینید.'],
  [AtSign, 'نام کاربری را بنویسید', 'نام کاربری تلگرام خودتان یا گیرنده هدیه را وارد کنید و با شماره موبایل وارد شوید.'],
  [FileCheck2, 'سفارش را پیگیری کنید', 'پس از بازبینی و ثبت سفارش، رسید را بارگذاری کنید و وضعیت تحویل را در حساب خود ببینید.'],
] as const
</script>

<template>
  <div class="home" :class="{ listing: servicesOnly }">
    <section v-if="!servicesOnly" class="hero">
      <div class="wrap stage">
        <div class="copy">
          <h1>خرید استارز و پرمیوم<br>تلگرام با <span>{{ display.brand }}<svg viewBox="0 0 200 14" preserveAspectRatio="none" aria-hidden="true"><path d="M2 11Q83 -8 197 9Q207 14 184 12Q90 3 6 14Z" fill="#ffc846"/></svg></span></h1>
          <p>{{ display.hero }}</p>
          <div class="choices">
            <a class="btn" :href="path('stars')"><Art kind="stars" />خرید استارز<ArrowLeft :size="19" /></a>
            <a class="btn secondary" :href="path('premium')"><Art kind="premium" />خرید پرمیوم<ArrowLeft :size="19" /></a>
          </div>
        </div>
        <div class="visual">
          <img :src="hero" alt="" width="1200" height="800" fetchpriority="high">
        </div>
      </div>
    </section>
    <section class="wrap services">
      <div class="title">
        <component :is="servicesOnly ? 'h1' : 'h2'"><Sparkles />خدمات {{ display.brand }}</component>
        <a class="text-link" :href="path('prices')">مشاهده قیمت‌ها <ArrowLeft :size="18" /></a>
      </div>
      <div class="catalog">
        <a v-for="key in products" :key="key" :href="path(key)" class="service ready">
          <Art :kind="key" />
          <h3>{{ labels[key] }}</h3>
          <span v-if="lowest(key)">از <b>{{ fa(lowest(key)!) }}</b> تومان</span>
          <span v-else>قیمت فعلاً در دسترس نیست</span>
          <span class="purchase">انتخاب و خرید <ChevronLeft :size="17" /></span>
        </a>
        <article v-for="[key, label, description] in upcoming" :key="key" class="service later">
          <Art :kind="key" />
          <h3>{{ label }}</h3>
          <span>به‌زودی</span>
          <p>{{ description }}</p>
        </article>
      </div>
      <p class="availability"><Info :size="16" />{{ copy.availability }}</p>
    </section>
    <section v-if="!servicesOnly" class="guide">
      <div class="wrap">
        <div class="title">
          <h2>چطور خرید کنیم؟</h2>
          <a :href="path('guide')" class="text-link">راهنمای کامل <ArrowLeft :size="18" /></a>
        </div>
        <ol>
          <li v-for="([icon,title,text],index) in steps" :key="title">
            <div class="step-icon"><component :is="icon" :size="27" /><b>{{ fa(index+1) }}</b></div>
            <h3>{{ title }}</h3>
            <p>{{ text }}</p>
          </li>
        </ol>
      </div>
    </section>
    <section v-if="!servicesOnly" class="wrap answers">
      <div>
        <h2>پرسش‌های متداول</h2>
        <a class="text-link" :href="path('faq')">همه پرسش‌ها <ArrowLeft :size="18" /></a>
      </div>
      <div>
        <details v-for="[question, answer] in featured" :key="question">
          <summary>{{ question }}<ChevronDown :size="18" /></summary>
          <p>{{ answer }}</p>
        </details>
      </div>
    </section>
  </div>
</template>

<style scoped>
.home { background: #fff }
.hero { overflow: hidden; background: linear-gradient(112deg,#ebe9ff 0%,#f3f2ff 45%,#faf9ff 83%,#f6f4ff 100%) }
.stage { display: grid; grid-template-columns: 1fr 1fr; align-items: center; padding-block: 48px 44px; min-height: 470px; position: relative }
.visual { width: 96%; justify-self: end }
.visual img { display: block; width: 100%; height: auto }
.copy h1 { font-size: clamp(40px, 4.25vw, 60px); font-weight: 890; line-height: 1.49 }
.copy h1 span { color: var(--brand); display: inline-block; position: relative }
.copy h1 svg { position: absolute; width: 102%; height: .23em; bottom: 0; right: 0 }
.copy p { font-size: clamp(16px, 1.34vw, 19px); color: #575777; margin-block: 20px 29px }
.choices { display: flex; gap: 15px }
.choices a { font-size: 17px; gap: 10px; min-height: 56px; padding-inline: 21px; border-radius: 16px; box-shadow: 0 5px 14px #5138b612 }
.choices a:not(.secondary) { box-shadow: 0 6px 17px #5632cb2d }
.choices .art { font-size: 28px }
.choices svg { margin-inline-start: 9px }
.services { padding-block: 45px 50px }
.title, .title > :first-child, .purchase, .availability, summary { display: flex; align-items: center }
.title { justify-content: space-between; gap: 10px; margin-bottom: 22px }
.title > :first-child, h2 { gap: 10px; font-size: 26px; font-weight: 870 }
.title > :first-child svg { color: var(--brand); width: 25px; height: 25px }
.catalog { display: grid; grid-template-columns: repeat(5,minmax(0,1fr)); gap: 18px }
.service {
  display: flex; flex-direction: column; align-items: center; text-align: center;
  border: 1px solid var(--line); padding: 22px 8px 20px; border-radius: 23px; background: white;
}
.service .art { font-size: 88px; margin-bottom: 12px }
.service h3, .guide h3 { font-size: 18px; font-weight: 800 }
.service > span:not(.art), .service p { margin-top: 7px; font-size: 14px; color: var(--muted) }
.service b { font-weight: 700; color: var(--ink) }
.ready { box-shadow: 0 6px 24px #161d5409; transition: border-color .2s, box-shadow .2s }
.ready:hover { border-color: #b4a4fa; box-shadow: 0 7px 20px #5935aa14 }
.service .purchase:last-child { gap: 4px; color: var(--brand); font-weight: 730; margin-top: 14px }
.later > span:last-of-type { border-radius: 20px; background: #f2f3f8; line-height: 25px; padding-inline: 12px; font-weight: 600 }
.service p { font-size: 13px; margin-top: 14px }
.availability { justify-content: center; gap: 7px; font-size: 13px; color: var(--muted); margin-top: 20px }
.guide { background: var(--body); padding-block: 50px 55px }
.guide ol { display: grid; grid-template-columns: repeat(3,1fr); gap: 54px; padding: 10px 0 0; list-style: none }
.step-icon { position: relative; width: 54px; height: 54px; margin-bottom: 20px; display: grid; place-items: center; background: #eae6ff; border-radius: 16px; color: var(--brand) }
.step-icon b { position: absolute; left: -7px; bottom: -6px; background: var(--brand); border-radius: 50%; color: white; font-size: 12px; width: 24px; height: 24px; border: 2px solid var(--body); text-align: center }
.guide p, .answers p { font-size: 15px; color: var(--muted); line-height: 2; margin-top: 9px }
.answers { display: grid; grid-template-columns: 1fr 2fr; padding-block: 64px 78px }
.answers a { margin-top: 8px }
details { border-bottom: 1px solid var(--line) }
summary { list-style: none; font-weight: 660; justify-content: space-between; gap: 15px; padding-block: 18px }
summary::-webkit-details-marker { display: none }
details[open] svg { transform: rotate(180deg) }
details[open] summary { color: var(--brand) }
.answers p { margin: 0 0 18px }
@media(max-width: 1100px) {
  .stage { min-height: 400px; grid-template-columns: 1.08fr 1fr }
  .catalog { gap: 12px }
  .service h3 { font-size: 16px }
  .service p { font-size: 12px }
  .choices a { padding-inline: 15px; gap: 6px; font-size: 16px }
}
@media(max-width: 930px) {
  .stage { min-height: 340px; grid-template-columns: 1.15fr 1fr; padding-block: 38px }
  .copy h1 { font-size: 4.7vw }
  .copy p { font-size: 15px; margin-block: 17px 23px }
  .choices { gap: 10px }
  .choices a { font-size: 15px; padding: 8px 12px; min-height: 47px }
  .choices svg { margin-inline-start: 0 }
  .catalog { grid-template-columns: repeat(6,1fr) }
  .service { grid-column: span 2; padding: 16px 6px }
  .service .art { font-size: 68px }
  .ready { grid-column: span 3 }
  .guide ol { gap: 24px }
}
@media(max-width: 720px) {
  .stage { grid-template-columns: 1fr; text-align: center; padding-block: 24px 30px; gap: 8px }
  .visual { grid-row: 1; width: min(78%,300px); margin-inline: auto }
  .copy h1 { font-size: clamp(29px, 8.65vw, 42px) }
  .copy p { font-size: clamp(13px,3.55vw,16px); margin-block: 10px 19px }
  .choices { justify-content: center }
  .choices a { width: min(48%,180px); min-height: 49px; font-size: 15px; border-radius: 13px; padding: 6px }
  .choices .art { font-size: 24px }
  .choices svg { width: 16px }
  .services { padding-block: 29px 32px }
  .title { margin-bottom: 14px }
  .title > :first-child, h2 { font-size: 20px; gap: 6px }
  .title > :first-child svg { width: 20px; height: 20px }
  .service { border-radius: 17px }
  .service > span:not(.art) { font-size: 13px }
  .service .art { margin-bottom: 7px }
  .later .art { font-size: 54px }
  .later h3 { font-size: 13px }
  .later p { display: none }
  .listing .later p { display: block }
  .availability { align-items: flex-start; font-size: 12px; margin-top: 16px }
  .availability svg { margin-top: 3px }
  .guide, .answers { padding-block: 32px }
  .guide ol, .answers { display: block }
  .guide li { display: grid; grid-template-columns: 48px 1fr; column-gap: 16px; margin-bottom: 22px }
  .guide li:last-child { margin-bottom: 0 }
  .step-icon { grid-row: span 2; width: 46px; height: 46px }
  .guide h3 { font-size: 16px }
  .guide p, .answers p, summary { font-size: 14px }
  .guide p { margin-top: 4px }
  .answers > div:first-child { display: flex; justify-content: space-between; align-items: center }
  .answers a { margin: 0 }
}
@media(max-width: 395px) {
  .catalog { gap: 8px }
  .later h3 { font-size: 12px }
  .title > :first-child { font-size: 18px }
  .service > span:not(.art) { font-size: 12px }
  .choices a { font-size: 14px }
}
@media(max-width: 360px) {
  .choices svg, .title > :first-child svg { display: none }
  .later h3 { font-size: 11px }
  .service { padding-inline: 3px }
}
</style>
