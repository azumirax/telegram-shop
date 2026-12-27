<script setup lang="ts">
import { computed, reactive } from 'vue'
import Confirmation from './Confirmation.vue'
import { stamp } from './business'
import { coins } from './ton'
import { conversion, supplyLabel, inventory, parseSupply, supplyFields, supplyRows, supplyScale, validReference, type Stock, type Supply } from './tonOperations'
import { useTonForm } from './useTonForm'

interface Registry { items: (Supply & { at: string })[]; stock: Stock }
const props = defineProps<{ csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const blank: Supply = {
  method: 'usdt', other_toman: '0', source: '', nano: '', usdt_micro: '', purchase_toman: '', reference_toman: '',
  trade_toman: '', withdrawal_toman: '', conversion_toman: '', reason: '',
}
const form = reactive({ ...blank })
const { data, reviewed, error, stale, success, load, clear, cancel, review, save } =
  useTonForm<Registry, Supply>('supply', props, pending, () => emit('unauthorized'), () => Object.assign(form, blank))
const fields = computed(() => (Object.keys(supplyFields) as (keyof typeof supplyFields)[])
  .filter(key => form.method !== 'ton' || !conversion(key)))
const held = computed(() => data.value?.stock.held !== '0')
const parsed = computed(() => parseSupply(form))
const duplicate = computed(() => data.value?.items.some(item => item.source.toUpperCase() === form.source.trim().toUpperCase()))
const projected = computed(() => !held.value && !duplicate.value && 'value' in parsed.value ? parsed.value.value : undefined)
function check() {
  if (!data.value || held.value) return
  if (!validReference(form.source.trim())) {
    error.value = 'شناسه سند باید ۳ تا ۶۴ نویسه باشه. فقط حرف انگلیسی، عدد انگلیسی، خط تیره و زیرخط مجازه.'
  } else if (duplicate.value) {
    error.value = 'این شناسه قبلا ثبت شده. سند قبلی رو بررسی کنین.'
  } else if ('error' in parsed.value) {
    error.value = parsed.value.error
  } else {
    review(parsed.value.value)
  }
}
</script>

<template>
  <template v-if="data">
    <p class="warning mb-4">این سند فقط موجودی آزمایشی رو تغییر می‌ده. از اینجا خرید یا انتقال واقعی انجام نمی‌شه.</p>
    <div class="grid xl:grid-cols-[1.65fr_1fr] items-start gap-4">
      <form class="panel" @submit.prevent="check" @input="clear">
        <h2>ثبت تامین دستی TON</h2>
        <p v-if="held" class="warning mt-3">هنوز <bdi>{{ coins(data.stock.held) }}</bdi> رزرو شده. بعد از مشخص شدن نتیجه سفارش‌ها، دوباره موجودی رو بگیرین.</p>
        <fieldset class="min-w-0" :disabled="pending || stale || held">
          <div class="grid sm:grid-cols-2 gap-4 mt-4">
            <label>روش تهیه
              <select class="field" v-model="form.method">
                <option value="usdt">خرید تتر و تبدیل به تون</option><option value="ton">خرید مستقیم تون</option>
              </select>
            </label>
            <label>شناسه یکتای سند
              <input v-model="form.source" class="field" maxlength="64" dir="ltr" autocomplete="off" placeholder="SUP-4028">
            </label>
            <label v-for="key in fields" :key="key">{{ supplyLabel(key, form.method) }}
              <input v-model="form[key]" class="field" dir="ltr" :inputmode="supplyScale(key) ? 'decimal' : 'numeric'"
                :maxlength="supplyScale(key) ? 22 : 19" autocomplete="off">
            </label>
          </div>
          <p class="bg-pale rounded-xl p-3 my-4">هر هزینه رو فقط یک بار حساب کنین. اگه هزینه‌ای نداشتین، توی همون قسمت صفر بنویسین.</p>
          <label>دلیل ثبت<input v-model="form.reason" class="field" autocomplete="off" maxlength="160"></label>
          <p class="hint mt-2">کلید، رمز یا اطلاعات شخصی رو وارد نکنین.</p>
        </fieldset>
        <p v-if="error" class="warning mt-4" role="alert">{{ error }}</p>
        <p v-if="success" class="success mt-4" role="status">سند ثبت شد. موجودی جدید رو بررسی کنین.</p>
        <div class="actions">
          <button v-if="stale || held" class="btn" type="button" @click="load">دریافت آخرین وضعیت</button>
          <template v-else>
            <button class="btn" :disabled="pending">مرور سند</button>
            <button class="btn white" type="button" :disabled="pending" @click="cancel">انصراف</button>
          </template>
        </div>
      </form>
      <div class="min-w-0">
        <section class="panel">
          <h2>بهای واقعی تامین</h2>
          <template v-if="'value' in parsed">
            <div v-for="[key, value] in supplyRows(parsed.value)" :key="key" class="detail flex-wrap"
              :class="{ 'bg-mint text-brand px-3 rounded-xl': key === 'جمع بهای تامین' }">
              <span>{{ key }}</span><bdi class="font-bold">{{ value }}</bdi>
            </div>
          </template>
          <p v-else class="mt-2">برای دیدن جمع هزینه، مقدارها و مبلغ‌های روی سند رو وارد کنین.</p>
          <p class="hint mt-2">نرخ مرجع فقط برای مقایسه‌ست. اختلاف قیمت رو دوباره به هزینه اضافه نمی‌کنیم. نرخ‌های واحد به نزدیک‌ترین تومان گرد شدن.</p>
        </section>
        <section class="panel mt-4">
          <h2>موجودی آزمایشی</h2>
          <div v-for="[key, value] in inventory(data.stock, projected)" :key="key" class="detail flex-wrap">
            <span>{{ key }}</span><bdi class="font-bold">{{ value }}</bdi>
          </div>
        </section>
      </div>
    </div>
    <section class="panel mt-4">
      <h2>آخرین سندهای تامین</h2>
      <p v-if="!data.items.length">هنوز سندی ثبت نشده.</p>
      <details v-for="item in data.items" :key="item.source" class="mt-3">
        <summary class="cursor-pointer"><bdi>{{ item.source }}</bdi> · <bdi>{{ coins(item.nano) }}</bdi> · {{ stamp(item.at) }} به وقت تهران</summary>
        <p class="mt-3">دلیل ثبت · {{ item.reason }}</p>
        <div v-for="[key, value] in supplyRows(item)" :key="key" class="detail flex-wrap">
          <span>{{ key }}</span><bdi class="font-bold">{{ value }}</bdi>
        </div>
      </details>
    </section>
    <Confirmation ref="modal" title="این سند رو ثبت کنیم؟" :reason="reviewed?.reason || ''"
      action="تایید و ثبت سند" :pending="pending"
      :authorization="reviewed ? { csrf, path: 'ton/supply', body: { ...reviewed, confirmed: true }, submit: save } : undefined"
      @reload="load" @unauthorized="emit('unauthorized')">
      <template v-if="reviewed">
        <div class="detail flex-wrap"><span>موجودی قبل و بعد</span>
          <bdi>{{ coins(data.stock.nano) }} ← {{ coins(String(BigInt(data.stock.nano) + BigInt(reviewed.nano))) }}</bdi></div>
        <div class="detail flex-wrap"><span>شناسه سند</span><bdi>{{ reviewed.source }}</bdi></div>
        <div v-for="[key, value] in supplyRows(reviewed)" :key="key" class="detail flex-wrap">
          <span>{{ key }}</span><bdi class="font-bold">{{ value }}</bdi>
        </div>
      </template>
    </Confirmation>
  </template>
  <p v-else-if="error" class="warning" role="alert">{{ error }} <button @click="load">تلاش دوباره</button></p>
  <p v-else role="status">داریم سندهای تامین رو می‌گیریم…</p>
</template>
