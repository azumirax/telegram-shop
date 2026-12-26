<script setup lang="ts">
import { computed, ref } from 'vue'
import { Braces, CircleCheck, Eye, LockKeyhole, MessageSquareText, Pencil, RotateCcw } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import { digits, lengthOf, sampleMessage, validName, validText, type Change, type Session } from './model'

const props = defineProps<{ state: Session; saved: boolean; pending: boolean }>()
const emit = defineEmits<{ save: [Change] }>()
const editable = props.state.permissions.includes('settings.edit')
const editing = ref(false)
const name = ref(props.state.shop_name)
const modal = ref<InstanceType<typeof Confirmation>>()
const ready = computed(() => editable && !props.pending && editing.value && validName(name.value) &&
  name.value.trim() !== props.state.shop_name)
const sample = computed(() => sampleMessage(
  props.state.appearance?.messages.welcome?.plain ?? 'سلام {first_name}، به فروشگاه {shop_name} خوش اومدی!',
  validName(name.value) ? name.value.trim() : props.state.shop_name,
))
function start(initial: string) {
  editing.value = true
  name.value = initial
}
function cancel() {
  editing.value = false
  name.value = props.state.shop_name
}
function submit() {
  if (ready.value) emit('save', { shop_name: name.value.trim(), reason: '' })
}
</script>

<template>
  <div class="settings-grid">
    <form class="panel" @submit.prevent="ready && modal?.show()">
      <div class="split pb-4 border-b border-line">
        <h2>نام فروشگاه</h2>
        <span v-if="!editable" class="pill neutral"><Eye />فقط مشاهده</span>
        <span v-else-if="editing" class="pill"><Pencil />در حال ویرایش</span>
      </div>
      <template v-if="editing">
        <div class="split mt-5 mb-2">
          <label for="new-name">نام جدید</label>
          <span class="hint">نام فعلی <b>{{ state.shop_name }}</b></span>
        </div>
        <input id="new-name" v-model="name" class="field" required :aria-invalid="!validName(name)" aria-describedby="limit">
        <div class="split mt-2">
          <span id="limit" :class="validName(name) ? 'hint' : 'invalid'">
            {{ name && !validText(name) ? 'نام معتبر وارد کنید.' : validName(name) ? '۲ تا ۴۰ نویسه' : 'نام باید بین ۲ تا ۴۰ نویسه باشد.' }}
          </span>
          <span class="hint">{{ digits(lengthOf(name)) }} از ۴۰</span>
        </div>
        <div class="actions">
          <button class="btn" :disabled="!ready">{{ pending ? 'در حال ذخیره…' : 'بررسی تغییرات' }}</button>
          <button type="button" class="btn white" :disabled="pending" @click="cancel">انصراف</button>
        </div>
      </template>
      <template v-else>
        <div v-if="saved" class="success mt-4" role="status"><CircleCheck />
          <div><b>نام فروشگاه ذخیره شد.</b><small class="block">مشتری نام جدید را در پیام بعدی می‌بیند.</small></div>
        </div>
        <div class="mt-4 mb-3"><span class="hint">نام فعلی</span><h2>{{ state.shop_name }}</h2></div>
        <div class="split detail"><span>نام پیش‌فرض</span><b>{{ state.default_shop_name }}</b></div>
        <div class="split detail"><span>طول مجاز نام</span><b>۲ تا ۴۰ نویسه</b></div>
        <div v-if="editable" class="actions">
          <button type="button" class="btn" @click="start(state.shop_name)"><Pencil />ویرایش نام</button>
          <button v-if="state.default_shop_name !== state.shop_name" type="button" class="btn white"
            @click="start(state.default_shop_name)"><RotateCcw />بازنشانی به {{ state.default_shop_name }}</button>
        </div>
        <p v-else class="flex items-center gap-2 bg-pale rounded-xl p-4 mt-4 text-sm">
          <LockKeyhole />برای تغییر نام، با مالک فروشگاه هماهنگ کنید.
        </p>
      </template>
    </form>
    <Confirmation v-if="editing" ref="modal" title="تغییر نام فروشگاه" action="ذخیره تغییرات" :pending="pending"
      reason="" @confirm="submit">
      <div class="detail"><span>نام فعلی</span><b>{{ state.shop_name }}</b></div>
      <div class="detail"><span>نام جدید</span><b>{{ name.trim() }}</b></div>
    </Confirmation>
    <section class="panel">
      <h2 class="flex items-center gap-2"><MessageSquareText /> نمونه پیام ربات</h2>
      <div class="sample"><div>{{ sample }}</div></div>
      <div class="details">
        <h3 class="flex items-center gap-2"><Braces />متغیر نام فروشگاه</h3>
        <p>ربات به جای <bdi class="font-mono text-brand">{shop_name}</bdi> نام فروشگاه را در پیام‌ها نشان می‌دهد.</p>
        <h3 class="flex items-center gap-2 pt-5 mt-5 border-t border-line"><RotateCcw />بازنشانی نام</h3>
        <p>مالک یا مدیر دارای مجوز ویرایش می‌تواند نام فروشگاه را به «{{ state.default_shop_name }}» برگرداند.</p>
      </div>
    </section>
  </div>
</template>

<style scoped>
.settings-grid { display: grid; grid-template-columns: minmax(0,1fr) min(369px,40%); gap: 22px; align-items: start; }
.actions { padding-top: 18px; border-top: 1px solid var(--color-line); }
.detail { border-top: 1px solid var(--color-line); min-height: 52px; font-size: 14px; }
.sample { white-space: pre-wrap; background: linear-gradient(125deg,#e4efd7,#d4ebe6); padding: 19px 12px; margin-top: 17px; border-radius: 12px; }
.sample > div { padding: 12px; font-size: 14px; background: white; border-radius: 12px 12px 12px 4px; }
.details { margin-top: 20px; }
.details p { font-size: 14px; margin-top: 6px; }
@media(max-width: 760px) {
  .settings-grid { grid-template-columns: 100%; gap: 16px; }
  section.panel { background: #e6f2eb; }
  .sample { background: transparent; padding: 0; margin-top: 6px; }
  .sample > div { background: transparent; padding: 0; }
  .details { display: none; }
}
</style>
