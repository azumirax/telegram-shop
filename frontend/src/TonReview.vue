<script setup lang="ts">
import { ref } from 'vue'
import Confirmation from './Confirmation.vue'
import { stamp } from './business'
import { coins } from './ton'
import { validReference } from './tonOperations'
import { useTonForm } from './useTonForm'

const decisions = { pending: 'در انتظار مدرک', rejected: 'رد ادعا' }
type Decision = keyof typeof decisions
interface Entry { revision: string; decision: Decision; evidence: string; reason: string }
interface History { revision: string; items: (Entry & { at: string })[] }
const props = defineProps<{ csrf: string; tx: string; nano: string | null }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const decision = ref<Decision>('pending'), evidence = ref(''), reason = ref('')
const { data, reviewed, error, stale, success, load, clear, cancel, review, save } =
  useTonForm<History, Entry & { tx: string }>('review', props, pending, () => emit('unauthorized'), () => {
    decision.value = 'pending'
    evidence.value = reason.value = ''
  }, '?tx=' + encodeURIComponent(props.tx))
function check() {
  if (!data.value) return
  if (!validReference(evidence.value.trim())) {
    error.value = 'مرجع مدرک باید ۳ تا ۶۴ نویسه باشه. فقط حرف انگلیسی، عدد انگلیسی، خط تیره و زیرخط مجازه.'
    return
  }
  review({ tx: props.tx, revision: data.value.revision, reason: reason.value.trim(), decision: decision.value, evidence: evidence.value.trim() })
}
</script>

<template>
  <div v-if="data" class="grid lg:grid-cols-2 gap-5 mt-5 pt-5 border-t border-line">
    <form class="min-w-0" @submit.prevent="check" @input="clear">
      <div class="split flex-wrap">
        <h2>بررسی مغایرت واریز</h2>
        <span class="pill neutral">{{ data.items.length ? decisions[data.items[0].decision] : 'نیاز به بررسی' }}</span>
      </div>
      <fieldset class="min-w-0" :disabled="pending || stale">
        <label class="block mt-4">وضعیت پرونده
          <select v-model="decision" class="field">
            <option v-for="(label, value) in decisions" :key="value" :value="value">{{ label }}</option>
          </select>
        </label>
        <p class="hint mt-2">{{ decision === 'pending'
          ? 'پرونده باز می‌مونه. شناسه درخواست مدرک رو ثبت کنین.'
          : 'فقط اگه مدرک کافی دارین، ادعا رو رد کنین.' }}</p>
        <label class="block mt-4">مرجع مدرک
          <input v-model="evidence" dir="ltr" class="field" autocomplete="off" maxlength="64" placeholder="TICKET-831">
        </label>
        <label class="block mt-4">دلیل تصمیم<input v-model="reason" class="field" autocomplete="off" maxlength="160"></label>
        <p class="hint mt-2">اطلاعات شخصی یا کلید کیف پول رو اینجا ننویسین.</p>
      </fieldset>
      <p class="warning mt-4">ثبت نتیجه فقط برای پیگیریه. اعتبار تغییر نمی‌کنه، پولی برنمی‌گرده و واریز پاک نمی‌شه.</p>
      <p v-if="error" role="alert" class="warning mt-4">{{ error }}</p>
      <p v-if="success" role="status" class="success mt-4">نتیجه ثبت شد. هیچ مبلغی تغییر نکرد.</p>
      <div class="actions">
        <button v-if="stale" class="btn" type="button" @click="load">دریافت آخرین وضعیت</button>
        <template v-else>
          <button class="btn" :disabled="pending">مرور نتیجه</button>
          <button class="btn white" type="button" :disabled="pending" @click="cancel">انصراف</button>
        </template>
      </div>
    </form>
    <section class="min-w-0 bg-pale rounded-xl p-4 self-start">
      <h3>سابقه پرونده</h3>
      <p v-if="!data.items.length" class="mt-2">هنوز نتیجه‌ای ثبت نشده.</p>
      <div v-for="entry in data.items" :key="entry.revision" class="mt-3 pt-3 border-t border-line">
        <small class="text-muted">نسخه {{ entry.revision }} · {{ stamp(entry.at) }} به وقت تهران</small>
        <p><b>{{ decisions[entry.decision] }}</b> · <bdi>{{ entry.evidence }}</bdi></p>
        <p>{{ entry.reason }}</p>
      </div>
    </section>
    <Confirmation ref="modal" title="نتیجه بررسی رو ثبت کنیم؟" :reason="reviewed?.reason || ''"
      action="تایید و ثبت نتیجه" :pending="pending" @confirm="save">
      <template v-if="reviewed">
        <div class="detail flex-wrap"><span>شناسه تراکنش</span><bdi dir="ltr">{{ reviewed.tx }}</bdi></div>
        <div class="detail flex-wrap"><span>مبلغ دریافتی</span><bdi>{{ coins(nano) }}</bdi></div>
        <div class="detail flex-wrap"><span>نتیجه</span><b>{{ decisions[reviewed.decision] }}</b></div>
        <div class="detail flex-wrap"><span>مرجع مدرک</span><bdi>{{ reviewed.evidence }}</bdi></div>
        <p class="warning my-2">تسویه، برگشت وجه و تغییر اعتبار انجام نمی‌شه.</p>
      </template>
    </Confirmation>
  </div>
  <p v-else-if="error" class="warning mt-4" role="alert">{{ error }} <button @click="load">تلاش دوباره</button></p>
  <p v-else role="status" class="mt-4">داریم سابقه بررسی رو می‌گیریم…</p>
</template>
