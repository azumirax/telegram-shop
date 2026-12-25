<script setup lang="ts">
import { computed } from 'vue'
import {
  ArrowLeft, ArrowUpLeft, ChevronDown, ChevronLeft, Headphones,
  Info, Megaphone, Phone,
} from '@lucide/vue'
import { display } from '../display'
import { infoPages, infoTitles, path } from '../storefront'

const props = defineProps<{ page: string; phone?: string }>()
const article = computed(() => infoPages[props.page]!)
const related = computed(() => Object.keys(infoPages).filter(key => key !== props.page))
const telephone = computed(() => {
  const value = props.phone?.replace(/[\s()-]/g, '')
  return value && /^(?:0|\+98)[1-9]\d{9}$/.test(value) ? value : undefined
})
</script>

<template>
  <div :key="page" class="wrap info-page">
    <nav class="breadcrumb" aria-label="موقعیت صفحه">
      <a :href="path('')">خانه</a>
      <ChevronLeft :size="16" aria-hidden="true" />
      <span aria-current="page">{{ article.title }}</span>
    </nav>
    <div class="layout">
      <article>
        <h1>{{ article.title }}</h1>
        <p class="intro">{{ article.intro }}</p>
        <p v-if="article.note" class="note">
          <Info :size="19" aria-hidden="true" />
          {{ article.note }}
        </p>
        <div v-if="page === 'contact'" class="channels">
          <a :href="display.supportUrl" target="_blank" rel="noopener noreferrer">
            <Headphones :size="23" aria-hidden="true" />
            <span>پشتیبانی تلگرام <bdi dir="ltr">@{{ display.support }}</bdi></span>
            <ArrowUpLeft :size="19" aria-hidden="true" />
          </a>
          <a :href="display.channelUrl" target="_blank" rel="noopener noreferrer">
            <Megaphone :size="23" aria-hidden="true" />
            <span>کانال رسمی <bdi dir="ltr">@{{ display.channel }}</bdi></span>
            <ArrowUpLeft :size="19" aria-hidden="true" />
          </a>
          <a v-if="telephone" :href="'tel:' + telephone">
            <Phone :size="23" aria-hidden="true" />
            <span>تماس تلفنی <bdi dir="ltr">{{ telephone }}</bdi></span>
            <ArrowUpLeft :size="19" aria-hidden="true" />
          </a>
        </div>
        <div v-if="page === 'faq'" class="questions">
          <details v-for="[question, answer] in article.sections" :key="question">
            <summary>
              {{ question }}
              <ChevronDown :size="20" aria-hidden="true" />
            </summary>
            <p>{{ answer }}</p>
          </details>
        </div>
        <div v-else :class="{ steps: page === 'guide' }">
          <section v-for="([heading, text], index) in article.sections" :key="heading">
            <span v-if="page === 'guide'" class="number">{{ (index + 1).toLocaleString('fa-IR') }}</span>
            <h2>{{ heading }}</h2>
            <p>{{ text }}</p>
          </section>
        </div>
        <div v-if="page === 'about'" class="actions">
          <a class="btn" :href="display.channelUrl" target="_blank" rel="noopener noreferrer">
            کانال رسمی {{ display.brand }} <ArrowUpLeft :size="18" aria-hidden="true" />
          </a>
          <a class="btn secondary" :href="path('contact')">تماس با ما</a>
        </div>
        <div v-else-if="page === 'guide'" class="actions">
          <a class="btn" :href="path('stars')">خرید استارز <ArrowLeft :size="18" aria-hidden="true" /></a>
          <a class="btn secondary" :href="path('premium')">خرید پرمیوم</a>
        </div>
        <div v-else-if="page !== 'contact'" class="actions">
          <a class="btn secondary" :href="path('contact')">
            <Headphones :size="20" aria-hidden="true" /> ارتباط با پشتیبانی
          </a>
        </div>
      </article>
      <nav class="related" aria-label="صفحه‌های مرتبط">
        <h2>بیشتر بخوانید</h2>
        <a v-for="key in related" :key="key" :href="path(key)">
          {{ infoTitles[key] }}
          <ChevronLeft :size="17" aria-hidden="true" />
        </a>
      </nav>
    </div>
  </div>
</template>

<style scoped>
.info-page { padding-block: 26px 52px; color: var(--ink); }
.breadcrumb, .actions, .note, .channels a, summary, .related a { display: flex; align-items: center; }
.breadcrumb { gap: 6px; margin-bottom: 24px; font-size: 14px; color: var(--muted); }
.breadcrumb a { color: var(--brand); padding-block: 10px; }
.info-page svg { flex-shrink: 0; }
.layout { display: grid; gap: 38px; align-items: start; }
h1, h2, p { margin: 0; }
h1 { font-size: clamp(28px, 4vw, 38px); line-height: 1.55; font-weight: 900; }
h2 { font-size: 19px; line-height: 1.75; font-weight: 800; }
p { color: var(--muted); line-height: 2; font-size: 16px; }
.intro { margin-block: 10px 24px; font-size: 17px; }
.note {
  align-items: flex-start;
  gap: 10px;
  padding: 14px 16px;
  border-radius: 14px;
  background: var(--tint);
  color: var(--ink);
  font-size: 14px;
  line-height: 1.9;
}
.note svg { margin-top: 3px; color: var(--brand); }
section { margin-top: 28px; }
section p { margin-top: 5px; }
.steps section { position: relative; padding-inline-start: 44px; }
.number {
  position: absolute;
  inset-inline-start: 0;
  top: 0;
  display: grid;
  width: 32px;
  height: 32px;
  place-items: center;
  color: var(--brand);
  background: var(--tint);
  border-radius: 50%;
  font-weight: 800;
}
.questions { margin-top: 16px; }
details { border-bottom: 1px solid var(--line); }
summary {
  justify-content: space-between;
  gap: 12px;
  padding: 20px 2px;
  font-size: 17px;
  font-weight: 700;
  line-height: 1.8;
  cursor: pointer;
  list-style: none;
}
summary::-webkit-details-marker { display: none; }
summary svg, details[open] summary, summary:hover { color: var(--brand); }
details[open] summary svg { transform: rotate(180deg); }
details p { padding-block-end: 20px; }
.channels { border: 1px solid var(--line); border-radius: 18px; background: white; }
.channels a { gap: 14px; min-height: 82px; padding: 14px 18px; color: var(--brand); }
.channels a + a { border-top: 1px solid var(--line); }
.channels span { display: flex; flex: 1; flex-wrap: wrap; justify-content: space-between; gap: 4px 18px; color: var(--ink); font-weight: 700; }
.channels bdi { font-weight: 600; color: var(--brand); }
.channels a:hover span { color: var(--brand); }
.actions { margin-top: 30px; flex-wrap: wrap; gap: 12px; }
.related { background: white; border: 1px solid var(--line); border-radius: 20px; padding: 22px; }
.related h2 { padding-bottom: 12px; }
.related a { color: var(--muted); justify-content: space-between; gap: 8px; min-height: 48px; font-size: 15px; }
.related a + a { border-top: 1px solid var(--line); }
.related a:hover { color: var(--brand); }
@media (min-width: 900px) {
  .info-page { padding-block: 36px 80px; }
  .layout { grid-template-columns: minmax(0, 750px) minmax(255px, 1fr); gap: clamp(48px, 7vw, 105px); }
  .related { position: sticky; top: 100px; }
}
</style>
