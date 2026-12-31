<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import Confirmation from './Confirmation.vue'
import { stamp } from './business'
import { keys, limits, riskDisplay, riskValue, type Risk } from './tonOperations'
import { useTonForm } from './useTonForm'

interface Change { revision: string; value: Risk; reason: string }
interface Settings { revision: string; value: Risk; history: (Change & { at: string })[] }
const props = defineProps<{ csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const form = reactive({} as Risk)
const reason = ref('')
const { data, reviewed, error, stale, success, load, clear, cancel, review, save } =
  useTonForm<Settings, Change>('risk', props, pending, () => emit('unauthorized'), snapshot => {
    for (const key of keys) form[key] = riskDisplay(key, snapshot.value[key])
    reason.value = ''
  })

const example = ref<'عادی' | 'نرخ کهنه' | 'جهش قیمت'>('عادی')
const examples = ['عادی', 'نرخ کهنه', 'جهش قیمت'] as const
const sample = computed(() => ({
  max_age_ms: example.value === 'نرخ کهنه' ? 6300 : 2100,
  skew_ms: 400, timeout_ms: 1200, spread_bps: null,
  jump_bps: example.value === 'جهش قیمت' ? 340 : 60, slippage_pips: 3000,
}))
const bad = computed(() => keys.find(key => riskValue(key, form[key]) === null))
const exceeded = computed(() => keys.filter(key => {
  if (key === 'spread_bps') return false
  const limit = Number(riskValue(key, form[key]))
  return key === 'max_age_ms' ? sample.value[key] >= limit : sample.value[key] > limit
}))
const differences = computed(() => keys.filter(key => data.value?.revision === '0' || data.value?.value[key] !== reviewed.value?.value[key]))

function check() {
  if (!data.value) return
  const value = {} as Risk
  for (const key of keys) {
    const n = riskValue(key, form[key])
    if (n === null) {
      error.value = '«' + limits[key].name + '» رو طبق راهنما اصلاح کنین.'
      return
    }
    value[key] = n
  }
  if (data.value.revision !== '0' && keys.every(key => data.value?.value[key] === value[key])) {
    error.value = 'هنوز هیچ حدی عوض نشده.'
    return
  }
  review({ value, reason: reason.value.trim(), revision: data.value.revision })
}
</script>

<template>
  <template v-if="data">
    <p class="warning mb-4">این حدها برای آزمایش قیمت تتر و تبدیل به TON هستن. قیمت سفارش‌های شبیه‌ساز رو تغییر نمی‌دن.</p>
    <div class="grid xl:grid-cols-[1.65fr_1fr] items-start gap-4">
      <form class="panel" @submit.prevent="check" @input="clear">
        <div class="split flex-wrap mb-4"><h2>زمان و تغییر قیمت</h2><span class="pill">نسخه {{ data.revision }}</span></div>
        <fieldset class="min-w-0" :disabled="pending || stale">
          <div class="grid sm:grid-cols-2 gap-4">
            <div v-for="(item, key) in limits" :key="key">
              <label>{{ item.name }} ({{ item.unit }})
                <input :disabled="key === 'spread_bps'" v-model="form[key]" dir="ltr" class="field" maxlength="10" inputmode="decimal"
                  :aria-invalid="riskValue(key, form[key]) === null" :aria-describedby="key">
              </label>
              <p :id="key" class="hint mt-1">بیشتر از صفر تا <bdi>{{ riskDisplay(key, item.cap) }}</bdi> {{ item.unit }}، تا {{ item.scale.toLocaleString('fa-IR') }} رقم اعشار</p>
            </div>
          </div>
          <div class="bg-pale p-3 rounded-xl my-4 text-sm">
            <p>سواپ‌ولت قیمت خرید و فروش جدا نمی‌ده. این حد فعلا غیرفعاله. اختلاف زمان رو بین دریافت قیمت تتر و پیشنهاد TON می‌سنجیم.</p>
            <p>جهش رو با آخرین نرخ معتبر می‌سنجیم. لغزش نشون می‌ده حداقل دریافتی چقدر از پیشنهاد کمتره.</p>
            <p>فاصله دریافت دوره‌ای نرخ و مهلت تایید خرید عوض نمی‌شن.</p>
          </div>
          <label>دلیل تغییر<input v-model="reason" class="field" maxlength="160" autocomplete="off" placeholder="چرا این حدها رو عوض می‌کنین؟"></label>
        </fieldset>
        <p v-if="error" role="alert" class="warning mt-4">{{ error }}</p>
        <p v-if="success" role="status" class="success mt-4">حدهای جدید ذخیره شدن.</p>
        <div class="actions">
          <button v-if="stale" class="btn" type="button" @click="load">دریافت آخرین وضعیت</button>
          <template v-else>
            <button class="btn" :disabled="pending">مرور تغییرات</button>
            <button class="btn white" type="button" :disabled="pending" @click="cancel">انصراف</button>
          </template>
        </div>
      </form>
      <section class="panel">
        <div class="split flex-wrap mb-4"><h2>آزمون حدها</h2><span class="pill neutral">داده ساختگی</span></div>
        <div class="flex flex-wrap gap-2">
          <button v-for="label in examples" :key="label" class="btn px-3" :class="{ white: example !== label }"
            :aria-pressed="example === label" @click="example = label">{{ label }}</button>
        </div>
        <div v-for="(item, key) in limits" :key="key" class="detail flex-wrap">
          <span>{{ item.name }}</span><b v-if="key === 'spread_bps'">داده نداریم</b><b v-else :class="{ invalid: !bad && exceeded.includes(key) }">
            <bdi>{{ riskDisplay(key, sample[key]) }}</bdi> {{ item.unit }}</b>
        </div>
        <p class="my-2" aria-live="polite" :class="bad || exceeded.length ? 'warning' : 'success'">
          {{ bad ? 'اول عددهای مشخص شده رو اصلاح کنین.' : exceeded.length
            ? 'بررسی متوقف شد. ' + exceeded.map(k => limits[k].name).join(' و ') + ' رو بررسی کنین.'
            : 'این نمونه توی محدوده انتخابی شماست.' }}
        </p>
        <p class="hint">فقط نتیجه همین نمونه رو می‌بینین. بدون قیمت معتبر و حجم کافی، قیمت خرید صادر نمی‌شه.</p>
      </section>
    </div>
    <section class="panel mt-4">
      <h2>سابقه تغییر حدها</h2>
      <p v-if="!data.history.length">هنوز تغییری ثبت نشده.</p>
      <details v-for="entry in data.history" :key="entry.revision" class="mt-3">
        <summary class="cursor-pointer">نسخه {{ entry.revision }} · {{ stamp(entry.at) }} به وقت تهران</summary>
        <p class="mt-3">دلیل تغییر · {{ entry.reason }}</p>
        <div v-for="(item, key) in limits" :key="key" class="detail flex-wrap">
          <span>{{ item.name }}</span><b><bdi>{{ riskDisplay(key, entry.value[key]) }}</bdi> {{ item.unit }}</b>
        </div>
      </details>
    </section>
    <Confirmation ref="modal" title="تغییر حدها رو تایید می‌کنین؟" :reason="reviewed?.reason || ''"
      action="تایید و ذخیره" :pending="pending"
      :authorization="reviewed ? { csrf, path: 'ton/risk', body: { ...reviewed, confirmed: true }, submit: save } : undefined"
      @reload="load" @unauthorized="emit('unauthorized')">
      <template v-if="reviewed">
        <div v-for="key in differences" :key="key" class="detail flex-wrap">
          <span>{{ limits[key].name }} ({{ limits[key].unit }})</span>
          <div><template v-if="data.revision !== '0'"><bdi>{{ riskDisplay(key, data.value[key]) }}</bdi> ← </template><bdi class="font-bold">{{ riskDisplay(key, reviewed.value[key]) }}</bdi></div>
        </div>
      </template>
    </Confirmation>
  </template>
  <p v-else-if="error" class="warning" role="alert">{{ error }} <button @click="load">تلاش دوباره</button></p>
  <p v-else role="status">داریم حدها رو می‌گیریم…</p>
</template>
