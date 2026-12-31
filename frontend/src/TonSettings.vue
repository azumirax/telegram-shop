<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ApiError, request } from './api'
import { validReason, type Session } from './model'
import { changes, denied, draft, failureText, limits, options, risk, validate, type Snapshot, type Terms } from './ton'
import Confirmation from './Confirmation.vue'
import TonConnection from './TonConnection.vue'
import TonHistory from './TonHistory.vue'
import TonRisk from './TonRisk.vue'

const props = defineProps<{ state: Session }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const owner = computed(() => props.state.role === 'owner')
const edit = computed(() => owner.value || props.state.permissions.includes('settings.edit') && !!saved.value?.value.pricing)
const sections = { risk: 'قیمت‌گذاری و ریسک', limits: 'فروش و واریز', market: 'حدود ریسک', connection: 'اتصال سرویس‌ها', history: 'سابقه تغییرات TON' }
const section = ref<keyof typeof sections>('risk')
const available = computed(() => Object.keys(sections).filter(k => {
  if (k === 'market') return owner.value && saved.value?.trial
  if (k === 'connection') return owner.value
  return k !== 'history' || props.state.permissions.includes('history.view')
}) as (keyof typeof sections)[])
const reason = ref(''), fixed = ref(false), notice = ref(''), success = ref(false)
const saved = ref<Snapshot>(), form = ref<ReturnType<typeof draft>>(), stale = ref(false)
const modal = ref<InstanceType<typeof Confirmation>>()
const reviewed = ref<{ revision: string; value: Terms; confirmed: true; reason: string }>()
const differences = computed(() => saved.value && reviewed.value ? changes(saved.value.value, reviewed.value.value) : [])

function reset(snapshot: Snapshot) {
  saved.value = snapshot
  const initial = snapshot.trial_defaults ?? snapshot.value
  form.value = draft(initial)
  fixed.value = !!initial.pricing && initial.pricing.markup_toman !== '0'
  reason.value = ''
  notice.value = ''
  stale.value = success.value = false
  reviewed.value = undefined
}
async function load() {
  if (pending.value) return
  pending.value = true
  try {
    reset(await request<Snapshot>('ton/settings'))
  } catch (e) {
    notice.value = failureText(e)
    pending.value = false
    if (denied(e)) emit('unauthorized')
  } finally {
    pending.value = false
  }
}
function review() {
  if (pending.value || !form.value || !saved.value || !edit.value || stale.value) return
  success.value = false
  const result = validate(form.value, fixed.value)
  if (!result.value) {
    notice.value = result.error ?? ''
    section.value = Object.values(limits).some(label => notice.value.includes(label)) ||
      notice.value.includes('بازه') ? 'limits' : 'risk'
    return
  }
  if (!validReason(reason.value)) {
    notice.value = 'دلیل تغییر رو توی ۱ تا ۱۶۰ حرف بنویسین.'
    return
  }
  if (!changes(saved.value.value, result.value).length) {
    notice.value = 'هنوز چیزی عوض نشده.'
    return
  }
  notice.value = ''
  reviewed.value = { revision: saved.value.revision, value: result.value, reason: reason.value.trim(), confirmed: true }
  modal.value?.show()
}
const sensitive = computed(() => differences.value.some(diff => diff.key !== 'refresh_minutes'))
async function save(authorized?: object) {
  if (sensitive.value && !authorized) return
  if (!reviewed.value || pending.value || stale.value) return
  pending.value = true
  try {
    reset(await request<Snapshot>('ton/settings', authorized ?? reviewed.value, props.state.csrf))
    success.value = true
  } catch (e) {
    stale.value = !(e instanceof ApiError) || ![401, 403, 422].includes(e.status)
    notice.value = stale.value && (!(e instanceof ApiError) || e.status !== 409)
      ? 'نتیجه ذخیره مشخص نیست. اول آخرین نسخه رو بگیرین.' : failureText(e)
    pending.value = false
    if (denied(e)) emit('unauthorized')
  } finally {
    pending.value = false
  }
}
onMounted(load)
</script>

<template>
  <div class="flex flex-wrap gap-2 mb-4" role="group" aria-label="تنظیمات TON">
    <button v-for="key in available" :key="key" class="btn" :class="{ white: section !== key }" :disabled="pending"
      :aria-current="section === key ? 'page' : undefined" @click="section = key">{{ sections[key] }}</button>
  </div>
  <TonConnection v-if="section === 'connection'" :csrf="state.csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
  <TonRisk v-else-if="section === 'market' && owner && saved?.trial" :csrf="state.csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
  <TonHistory v-else-if="section === 'history'" @unauthorized="emit('unauthorized')" />
  <form v-else-if="form && saved" class="panel" @submit.prevent="review" @input="success = false; if (!stale) notice = ''">
    <div class="split flex-wrap">
      <h2>{{ sections[section] }}</h2><span class="pill neutral">نسخه {{ saved.revision }}</span>
    </div>
    <p class="warning my-4">فقط برای آزمایشه. اینجا پول واقعی جابه‌جا نمی‌شه.</p>
    <p v-if="!owner" class="mb-4">{{ edit ? 'فقط می‌تونین فاصله دریافت نرخ رو عوض کنین.' : 'فعلا فقط می‌تونین تنظیمات رو ببینین.' }}</p>
    <p v-if="saved.trial_defaults" class="mb-4">این عددها برای آزمایشن و هنوز ذخیره نشدن. توی «فروش و واریز» گزینه دلخواه رو روشن کنین و تغییرها رو ذخیره کنین.</p>
    <p v-else-if="edit && !saved.value.pricing" class="mb-4">برای شروع، قیمت‌گذاری و بازه خرید توی «فروش و واریز» رو کامل کنین.</p>
    <details v-if="section === 'risk'" class="mb-5 bg-pale rounded-xl p-4">
      <summary class="cursor-pointer font-bold">قیمت خرید چطور حساب می‌شه؟</summary>
      <p class="mt-2">توی آزمایش، نرخ‌ها ساختگی‌ان. قیمت پایه هر TON از ضرب قیمت تتری اون در قیمت تومانی تتر به دست میاد.</p>
      <p>سود رو به مبلغ خرید اضافه می‌کنیم. اگه مبلغ ثابت انتخاب کنین، فقط یک بار برای کل سفارش حسابش می‌کنیم.</p>
      <p>برای شارژ با TON، قیمت پایه رو تا پایان مهلت فاکتور ثابت نگه می‌داریم.</p>
    </details>
    <p v-else-if="owner && saved.trial" class="mb-5">موجودی و رزروها رو
      <a href="/admin/#ton" target="_blank" rel="noopener" class="text-brand underline">توی گزارش سفارش‌های TON</a> ببینین.</p>
    <fieldset :disabled="pending || !edit || stale">
      <div v-if="section === 'risk'" class="grid sm:grid-cols-2 gap-5">
        <label v-for="(label, key) in risk" :key="key">{{ label }}
          <input v-model="form[key]" class="field" inputmode="numeric" maxlength="19" dir="ltr"
            :disabled="!owner && key !== 'refresh_minutes'">
        </label>
        <label>روش سود
          <select v-model="fixed" class="field" :disabled="!owner">
            <option :value="false">درصدی</option><option :value="true">مبلغ ثابت برای هر سفارش</option>
          </select>
        </label>
        <label v-if="fixed">سود ثابت هر سفارش (تومان)
          <input v-model="form.markup_toman" class="field" inputmode="numeric" maxlength="19" dir="ltr" :disabled="!owner">
        </label>
        <label v-else>سود درصدی (٪)
          <input v-model="form.markup_bps" class="field" inputmode="decimal" maxlength="22" dir="ltr" :disabled="!owner">
        </label>
        <p class="hint self-end">کارمزد با فروشگاهه. اگه کارمزد از سقف بیشتر بشه یا سود از حداقل کمتر بشه، خرید انجام نمی‌شه.</p>
      </div>
      <fieldset v-else class="grid sm:grid-cols-2 gap-5" :disabled="!owner">
        <label v-for="(label, key) in limits" :key="key">{{ label }}
          <input v-model="form[key]" class="field" inputmode="decimal" dir="ltr" maxlength="22">
        </label>
        <p class="hint self-end">مقدار TON رو تا ۹ رقم اعشار بنویسین. برای واریز، حداقل، حداکثر و مهلت لازمه.</p>
        <label v-for="(label, key) in options" :key="key" class="flex items-center gap-3">
          <input v-model="form[key]" type="checkbox" :disabled="!saved.trial && !saved.value[key]">{{ label }}
        </label>
        <p v-if="!saved.trial" class="warning sm:col-span-2">حساب آزمایشی مالک فعال نیست. فعلا فروش و واریز رو روشن نکنین.</p>
      </fieldset>
      <template v-if="edit">
        <label class="block mt-6">دلیل تغییر
          <input v-model="reason" class="field" maxlength="160" placeholder="چرا این تنظیمات رو عوض می‌کنین؟">
        </label>
        <p class="hint mt-2">هر دو بخش با هم ذخیره می‌شن. توی دلیل، کلید یا اطلاعات شخصی ننویسین.</p>
      </template>
    </fieldset>
    <p v-if="notice" class="warning mt-4" role="alert">{{ notice }}</p>
    <p v-if="success" class="success mt-4" role="status">ذخیره شد. از درخواست بعدی تنظیمات جدید رو به کار می‌بریم.</p>
    <div v-if="edit" class="actions">
      <button v-if="stale" type="button" class="btn" :disabled="pending" @click="load">دریافت آخرین نسخه</button>
      <template v-else>
        <button class="btn" :disabled="pending">مرور تغییرات</button>
        <button type="button" class="btn white" :disabled="pending" @click="reset(saved)">انصراف</button>
      </template>
    </div>
    <Confirmation ref="modal" title="این تغییرها رو ذخیره کنیم؟" :reason="reviewed?.reason ?? ''"
      action="تایید و ذخیره" :pending="pending" @confirm="save()"
      :authorization="reviewed && sensitive ? { csrf: state.csrf, path: 'ton/settings', body: reviewed, submit: save } : undefined"
      @reload="load" @unauthorized="emit('unauthorized')">
      <div v-for="change in differences" :key="change.label" class="detail flex-wrap">
        <span>{{ change.label }}</span><div><bdi>{{ change.before }}</bdi> ← <bdi class="font-bold">{{ change.after }}</bdi></div>
      </div>
    </Confirmation>
  </form>
  <p v-else-if="notice" class="warning" role="alert">{{ notice }} <button @click="load">تلاش دوباره</button></p>
  <p v-else role="status">داریم تنظیمات رو می‌گیریم…</p>
</template>
<style scoped>
fieldset { min-width: 0; }
.field:disabled, fieldset:disabled .field { background: #f3f6f5; color: #60726e; }
</style>
