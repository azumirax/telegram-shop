<script setup lang="ts">
import { computed } from 'vue'
import { ArrowRight, CheckCheck, EllipsisVertical, Eye, Keyboard, Mic, Paperclip, Send, Smile } from '@lucide/vue'
import { botLink, digits, menuRows, sampleMessage, shopTitle, time, type Appearance } from './model'

const props = defineProps<{ data: Appearance; shopName: string; botUrl: string }>()
const rows = computed(() => menuRows(props.data))
const link = computed(() => botLink(props.botUrl))
const message = computed(() => props.data.messages.welcome.plain)
const stamp = time(new Date())
const labels = { default: 'پیش‌فرض', primary: 'آبی', danger: 'قرمز', success: 'سبز' }
const colors = computed(() => new Set(rows.value.flatMap(([, row]) => row.map(button => button.color))))
</script>

<template>
  <div class="appearance">
    <header class="lead">
      <div><h1>ظاهر و منوها</h1><p>پیش‌نمایش ساده منوی اصلی مشتری در تلگرام</p></div>
    </header>
    <a v-if="link" class="btn" :href="link" target="_blank" rel="noopener noreferrer"><Send />ویرایش در تلگرام</a>
    <span v-else class="hint unavailable">پیوند ربات در دسترس نیست.</span>
    <section class="panel summary">
      <div class="split">
        <h2>منوی اصلی مشتری</h2>
        <span class="pill neutral"><Eye />فقط مشاهده</span>
      </div>
      <h3 class="mt-4 pt-3 border-t border-line">متن خوشامدگویی</h3>
      <div class="template bg-[#f7f9f8] rounded-lg px-3 py-2 mt-2 mb-4 whitespace-pre-wrap">
        <template v-for="(part, i) in message.split(/(\{(?:shop_name|first_name)\})/)" :key="i">
          <bdi v-if="part.startsWith('{')" dir="ltr" class="font-mono bg-mint text-brand text-[13px] font-semibold rounded px-1">{{ part }}</bdi>
          <template v-else>{{ part }}</template>
        </template>
      </div>
      <div class="split flex-wrap mb-1">
        <h3>چیدمان دکمه‌ها</h3>
        <div class="flex gap-3">
          <span v-for="color in colors" :key="color" class="hint flex items-center gap-1">
            <i :class="'key-' + color"></i>{{ labels[color] }}
          </span>
        </div>
      </div>
      <div v-for="[number, buttons] in rows" :key="number" class="menu-row">
        <span class="hint w-14">ردیف {{ digits(number) }}</span>
        <div class="grow grid grid-cols-2 gap-2">
          <span v-for="button in buttons" :key="button.position" class="flex gap-2 items-center text-sm">
            <span v-if="button.emoji" class="text-base">{{ button.emoji }}</span>
            {{ button.title }} <i :class="'key-' + button.color" :aria-label="labels[button.color]"></i>
          </span>
        </div>
      </div>
      <div class="mt-4 bg-pale text-brand rounded-xl flex gap-3 p-4">
        <Send />
        <div>
          <b>ویرایش در پنل ربات</b>
          <p class="mt-1 text-sm">برای تغییر پیام، ایموجی، رنگ یا جای دکمه‌ها، «مدیریت ظاهر و منوها» را در تلگرام باز کنید.</p>
        </div>
      </div>
    </section>
    <section class="panel preview">
      <div class="split"><h2>پیش‌نمایش مشتری</h2><span class="pill"><CheckCheck />همگام شده</span></div>
      <div class="chat">
        <div class="chat-bar flex gap-2 items-center">
          <ArrowRight /><img src="./assets/mark.svg" width="36" height="36" class="rounded-full" alt="">
          <div><b>{{ shopTitle(shopName) }}</b><small class="block">ربات</small></div>
          <EllipsisVertical class="mr-auto" />
        </div>
        <div class="conversation">
          <div class="outgoing" dir="ltr">/start <small>{{ stamp }}</small> <CheckCheck /></div>
          <div class="reply">
            <div class="whitespace-pre-wrap">{{ sampleMessage(message, shopName) }}</div>
            <small class="block text-left text-muted">{{ stamp }}</small>
          </div>
        </div>
        <div class="composer flex items-center gap-3" aria-hidden="true">
          <Mic /><Paperclip /><Keyboard /> پیام <Smile class="mr-auto" />
        </div>
        <div class="keyboard" aria-label="دکمه‌های منوی مشتری">
          <div v-for="[number, buttons] in rows" :key="number" class="flex gap-1.5">
            <div v-for="button in buttons" :key="button.position" class="key" :class="'key-' + button.color">
              <span v-if="button.emoji">{{ button.emoji }}</span>{{ button.title }}
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.appearance { display: grid; grid-template-columns: minmax(0, 1fr) min(418px,45%); column-gap: 22px; }
.appearance > .btn, .unavailable { justify-self: end; align-self: center; margin-bottom: 24px; }
.template { line-height: 2.1; }
.menu-row { display: flex; align-items: center; min-height: 42px; gap: 12px; border-bottom: 1px solid var(--color-line); padding-block: 5px; }
i { display: inline-block; height: 9px; width: 9px; border-radius: 50%; flex-shrink: 0; }
i.key-default { border: 1px solid #a9b7b4; }
.preview { display: flex; flex-direction: column; }
.chat { display: flex; flex: 1; flex-direction: column; margin-top: 15px; border: 1px solid #dde3e5; border-radius: 15px; overflow: hidden; }
.chat-bar { color: white; background: #538cb0; min-height: 55px; padding-inline: 14px; line-height: 1.45; }
.conversation { background: radial-gradient(circle at 20% 20%,#ffffff42 1px,transparent 2px) 0 0 / 20px 20px,
  linear-gradient(135deg,#a6dad4,#e3eebf); flex: 1; display: flex; flex-direction: column; justify-content: center;
  padding: 14px; gap: 11px; font-size: 14px; line-height: 1.85; }
.conversation small { font-size: 11px; }
.outgoing { align-self: flex-start; background: #e5ffcc; padding: 7px 11px; border-radius: 14px 14px 4px 14px; display: flex; align-items: end; gap: 5px; }
.outgoing svg, .outgoing small { color: #46744b; }
.outgoing svg { width: 14px; }
.reply { align-self: flex-end; background: white; padding: 8px 12px; border-radius: 14px 14px 14px 4px; }
.composer { min-height: 43px; color: #788990; padding-inline: 12px; font-size: 13px; }
.keyboard { display: grid; gap: 5px; padding: 7px; background: #dce5ee; }
.key { flex: 1; display: flex; align-items: center; justify-content: center; text-align: center; gap: 5px; min-height: 39px; border-radius: 8px; font-size: 13.5px; font-weight: 630; padding: 3px; min-width: 0; }
.key span { font-size: 16px; }
.key-default { background: white; color: #1d2b39; }
.key-primary { background: #267fca; color: white; }
.key-success { background: #208453; color: white; }
.key-danger { background: #c74848; color: white; }
@media(max-width: 760px) {
  .appearance { display: flex; flex-direction: column; }
  .appearance > .btn, .unavailable { order: 3; margin: 13px 0 0; align-self: stretch; }
  .summary { display: none; }
  .preview { padding: 13px; }
  .chat { margin-top: 10px; }
  .chat-bar { min-height: 44px; font-size: 13px; }
  .chat-bar img { width: 30px; }
  .conversation { padding: 9px 12px; gap: 7px; min-height: 147px; font-size: 13px; }
  .composer { min-height: 35px; }
  .key { font-size: 12.5px; min-height: 36px; }
}
</style>
