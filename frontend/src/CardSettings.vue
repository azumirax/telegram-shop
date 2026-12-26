<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { Check, RefreshCw } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import ReasonField from './ReasonField.vue'
import StatusToast from './StatusToast.vue'
import { ApiError, errorMessage, request } from './api'
import { amount, money, operationError, stamp, uncertain } from './business'
import { cardDigits, cardError, type CardSettings } from './card'
import { digits, validReason } from './model'

const props = defineProps<{ csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const modal = ref<InstanceType<typeof Confirmation>>()
const toast = ref<InstanceType<typeof StatusToast>>()
const saved = shallowRef<CardSettings>()
const numberInput = ref<HTMLInputElement>(), holderInput = ref<HTMLInputElement>()
const low = ref(''), high = ref(''), reason = ref(''), enabled = ref(false)
const suffix = ref(''), replacing = ref(false), invalid = ref('')
const failure = ref(''), loading = ref(false), stale = ref(false)
const path = 'rules?section=card'
const controller = new AbortController()
const minimum = computed(() => amount(low.value))
const maximum = computed(() => amount(high.value))
const dirty = computed(() => !!saved.value && (replacing.value || enabled.value !== saved.value.enabled ||
  minimum.value !== saved.value.minimum || maximum.value !== saved.value.maximum))
const limitsIssue = computed(() => {
  const a = minimum.value, b = maximum.value
  if (Number.isNaN(a) || Number.isNaN(b)) return 'مبالغ را به تومان و با عدد صحیح مثبت وارد کنید.'
  if (!!a !== !!b) return 'حداقل و حداکثر را با هم وارد کنید.'
  if (a && b && b < a) return 'حداکثر نباید کمتر از حداقل باشد.'
  return ''
})
const enableHint = computed(() => {
  if (!saved.value?.ready) return 'ذخیره امن مقصد در سرور آماده نیست.'
  if (invalid.value) return invalid.value
  if (!saved.value.configured && !replacing.value) return 'ابتدا شماره و نام کامل دارنده را وارد کنید.'
  if (limitsIssue.value || !minimum.value || !maximum.value) return 'حداقل و حداکثر شارژ را تعیین کنید.'
  return ''
})
const ready = computed(() => saved.value?.ready && dirty.value && !pending.value && !loading.value && !stale.value &&
  !invalid.value && !limitsIssue.value && (!enabled.value || !enableHint.value) && validReason(reason.value))

// Only the redacted preview and validity are reactive. Clear both inputs on every POST.
function inputs() {
  return { number: cardDigits(numberInput.value?.value ?? ''), holder: holderInput.value?.value.trim() ?? '' }
}
function validate() {
  const { number, holder } = inputs()
  replacing.value = !!(number || holder)
  invalid.value = cardError(number, holder, reason.value)
  suffix.value = number && !invalid.value ? '•••• ' + number.slice(-4) : ''
}
function clear() {
  if (numberInput.value) numberInput.value.value = ''
  if (holderInput.value) holderInput.value.value = ''
  replacing.value = false
  suffix.value = invalid.value = ''
}
function reset(next: CardSettings) {
  clear()
  saved.value = next
  enabled.value = next.enabled
  low.value = String(next.minimum ?? '')
  high.value = String(next.maximum ?? '')
  reason.value = failure.value = ''
  stale.value = false
}
async function load() {
  loading.value = true
  failure.value = ''
  try {
    reset(await request<CardSettings>(path, undefined, undefined, controller.signal))
  } catch (error) {
    if (controller.signal.aborted) return
    failure.value = errorMessage(error)
    if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
  } finally { loading.value = false }
}
onMounted(load)
onUnmounted(() => { controller.abort(); clear() })
function review() {
  validate()
  if (ready.value) modal.value?.show()
}
async function save() {
  if (!ready.value || !saved.value) return
  pending.value = true
  failure.value = ''
  const { revision, rules_revision } = saved.value
  try {
    const response = request<CardSettings>(path, {
      revision, rules_revision, ...inputs(), enabled: enabled.value,
      minimum: minimum.value, maximum: maximum.value, reason: reason.value.trim(),
    }, props.csrf)
    clear()
    reset(await response)
    toast.value?.show('تغییرات کارت‌به‌کارت ذخیره شد.')
  } catch (error) {
    // Never silently fall back to the old card after a failed replacement.
    reset(saved.value)
    failure.value = operationError(error)
    stale.value = uncertain(error) || error instanceof ApiError && error.status === 409
    if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
  } finally { pending.value = false }
}
</script>

<template>
  <StatusToast ref="toast" />
  <div v-if="failure" role="alert" class="warning split flex-wrap mb-4">
    {{ failure }}
    <button v-if="stale || !saved" class="btn white" :disabled="loading" @click="load"><RefreshCw />دریافت آخرین نسخه</button>
  </div>
  <p v-if="loading" role="status">دریافت تنظیمات کارت‌به‌کارت…</p>
  <div v-else-if="saved" class="cards">
    <form class="panel" autocomplete="off" @submit.prevent="review" @input="validate">
      <div class="split pb-4 border-b border-line mb-4">
        <h2>کارت مقصد</h2>
        <span class="pill" :class="{ neutral: !saved.enabled || dirty }">{{ dirty ? 'ذخیره نشده' : saved.enabled ? 'فعال' : 'خاموش' }}</span>
      </div>
      <fieldset :disabled="stale || pending" class="grid gap-4">
        <div class="pair">
          <label>شماره کارت<input ref="numberInput" type="password" autocomplete="new-password" inputmode="numeric"
            class="field" dir="ltr" maxlength="32" :disabled="!saved.ready" :placeholder="saved.masked_number || '۱۶ رقم'" /></label>
          <label>نام و نام خانوادگی دارنده<input ref="holderInput" autocomplete="off" maxlength="100" class="field"
            :disabled="!saved.ready" :placeholder="saved.masked_holder || 'نام کامل'" /></label>
        </div>
        <p class="hint">برای تغییر مقصد، شماره و نام کامل دارنده را با هم وارد کنید.</p>
        <p v-if="invalid" id="card-hint" class="invalid" role="alert">{{ invalid }}</p>
        <div class="pair">
          <label>حداقل به تومان<input v-model="low" class="field" inputmode="numeric" /></label>
          <label>حداکثر به تومان<input v-model="high" class="field" inputmode="numeric" /></label>
        </div>
        <p v-if="limitsIssue" class="invalid" role="alert">{{ limitsIssue }}</p>
        <p class="hint">این بازه بین کارت‌به‌کارت، شارژ دستی و درگاه مشترک است.</p>
        <div>
          <div class="split flex-wrap">
            <label class="flex gap-2 items-center"><input v-model="enabled" type="checkbox"
              :aria-describedby="enableHint ? 'card-hint' : undefined" :disabled="!enabled && !!enableHint" />کارت‌به‌کارت فعال باشد</label>
            <button v-if="enableHint && !enabled" type="button" class="why" aria-describedby="card-hint"
              @click="toast?.show(enableHint)">چرا غیرفعال است؟</button>
          </div>
          <p v-if="enableHint && !invalid" class="hint mt-2" id="card-hint">{{ enableHint }}</p>
        </div>
        <ReasonField v-if="dirty" v-model="reason" />
        <div class="actions">
          <button class="btn" :disabled="!ready"><Check />بررسی تغییرات</button>
          <button type="button" class="btn white" :disabled="!dirty" @click="reset(saved)">انصراف</button>
        </div>
      </fieldset>
    </form>
    <section class="panel">
      <div class="split flex-wrap mb-4 border-b border-line pb-4">
        <h2>سابقه تغییرات</h2><span class="pill neutral">نسخه {{ digits(saved.revision) }}</span>
      </div>
      <p v-if="!saved.history.length" class="hint">تغییری ثبت نشده است.</p>
      <details v-for="(item, i) in saved.history" :key="item.revision" :open="i === 0" class="py-3 border-b border-line">
        <summary class="cursor-pointer">{{ stamp(item.at) }} · {{ item.enabled ? 'فعال' : 'خاموش' }}</summary>
        <div class="detail"><span>کارت مقصد</span><bdi dir="ltr">{{ item.masked_number }}</bdi></div>
        <div class="detail"><span>دارنده کارت</span><b>{{ item.masked_holder }}</b></div>
        <div class="detail"><span>حداقل شارژ</span><b>{{ money(item.minimum) }}</b></div>
        <div class="detail"><span>حداکثر شارژ</span><b>{{ money(item.maximum) }}</b></div>
        <p v-if="item.reason" class="mt-2 text-sm">{{ item.reason }}</p>
      </details>
    </section>
    <Confirmation ref="modal" title="تایید تغییر کارت‌به‌کارت" action="ذخیره تغییرات" :pending="pending" :reason="invalid ? '' : reason" @confirm="save">
      <div class="detail"><span>کارت مقصد</span><bdi dir="ltr">{{ suffix || saved.masked_number || 'ثبت نشده' }}</bdi></div>
      <div class="detail"><span>نام دارنده</span><b>{{ replacing ? 'جدید' : 'بدون تغییر' }}</b></div>
      <div class="detail"><span>حداقل شارژ</span><b>{{ money(minimum) }}</b></div>
      <div class="detail"><span>حداکثر شارژ</span><b>{{ money(maximum) }}</b></div>
      <div class="detail"><span>وضعیت</span><b>{{ enabled ? 'فعال' : 'خاموش' }}</b></div>
    </Confirmation>
  </div>
</template>

<style scoped>
.cards { display: grid; grid-template-columns: minmax(0,1.13fr) minmax(0,1fr); gap: 20px; align-items: start; }
.pair { display: grid; gap: 16px; grid-template-columns: repeat(2,minmax(0,1fr)); }
@media(max-width: 850px) { .cards { grid-template-columns: minmax(0,1fr); } }
@media(max-width: 570px) { .pair { grid-template-columns: minmax(0,1fr); } }
</style>
