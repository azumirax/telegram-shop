<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { Check, CircleCheck, LockKeyhole, RefreshCw } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import { ApiError, errorMessage, request } from './api'
import { operationError, stamp, uncertain, type Rules } from './business'
import { digits, validReason } from './model'
import { resultLabel, validDestination, type Gateway, type ProviderName, type ProviderState, type Template } from './providers'

const props = defineProps<{ name: ProviderName; csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const sms = ref<Rules['sms'] | null>(null)
const gateway = ref<Gateway | null>(null)
const saved = shallowRef<ProviderState>()
const secret = ref<HTMLInputElement>()
const invalidKey = ref(false), privateReason = ref(false)
const keyChanged = ref(false), enabled = ref(false), testing = ref(false), loading = ref(false), stale = ref(false)
const failure = ref(''), success = ref(''), reason = ref('')
const modal = ref<InstanceType<typeof Confirmation>>()
const service = props.name === 'sms' ? 'SMS.ir' : 'بزن به کارت'
const path = 'providers/' + props.name
const controller = new AbortController()
const proposed = computed(() => sms.value && { ...sms.value, template_id: sms.value.template_id || null })
const templateChanged = computed(() => proposed.value?.template_id !== saved.value?.sms?.template_id ||
  sms.value?.parameter !== saved.value?.sms?.parameter)
const dirty = computed(() => saved.value && (keyChanged.value || enabled.value !== saved.value.enabled ||
  JSON.stringify(proposed.value) !== JSON.stringify(saved.value.sms) ||
  JSON.stringify(gateway.value) !== JSON.stringify(saved.value.gateway)))
const credentialsChanged = computed(() => keyChanged.value || templateChanged.value)
const canEnable = computed(() => !!sms.value && saved.value?.can_enable && !credentialsChanged.value)
const availableTemplates = computed(() => saved.value?.templates.filter(t => t.parameters.length === 1) ?? [])
const validation = computed(() => {
  if (gateway.value && ![gateway.value.callback_url, gateway.value.return_url].every(url =>
    validDestination(url, window.location.origin))) return 'نشانی باید امن و روی دامنه همین پنل باشد. پارامتر یا نشانه اضافه مجاز نیست.'
  if (invalidKey.value)
    return 'کلید را بدون فاصله و با نویسه‌های لاتین وارد کنید.'
  if (privateReason.value)
    return 'اطلاعات خصوصی را در دلیل تغییر ننویسید.'
  if (enabled.value && !canEnable.value) return 'ابتدا سرویس را خاموش ذخیره کنید و اتصال را دوباره بررسی کنید.'
  return ''
})
const ready = computed(() => validReason(reason.value) && !pending.value && !loading.value &&
  !stale.value && !validation.value && saved.value)
const canTest = computed(() => !!saved.value?.configured && gateway.value?.environment !== 'live' && !dirty.value && !pending.value && !stale.value)
const testHint = computed(() => {
  if (stale.value) return 'آخرین نسخه تنظیمات را دریافت کنید.'
  if (dirty.value) return 'ابتدا تغییرات را ذخیره کنید یا انصراف بزنید.'
  if (!saved.value?.configured) return 'ابتدا کلید را وارد و ذخیره کنید.'
  if (gateway.value?.environment === 'live') return 'بررسی حساب فقط در محیط آزمایشی در دسترس است.'
  if (!saved.value.available) return 'کلیدهای داخلی سرور آماده نیستند.'
  if (reason.value.trim() && !validReason(reason.value)) return 'دلیل را کامل کنید یا خالی بگذارید.'
  return ''
})
function forget() {
  if (secret.value) secret.value.value = ''
  keyChanged.value = invalidKey.value = privateReason.value = false
}
function checkPrivateReason() {
  const value = secret.value?.value
  privateReason.value = !!value && reason.value.includes(value)
}
function changeKey() {
  const value = secret.value?.value ?? ''
  keyChanged.value = !!value
  invalidKey.value = !!value && !/^[!-\x7e]{1,1024}$/.test(value)
  checkPrivateReason()
  if (keyChanged.value) enabled.value = false
}
function reset(next: ProviderState) {
  if (next.name !== props.name) throw new Error('Unexpected service')
  forget()
  saved.value = next
  enabled.value = next.enabled
  sms.value = structuredClone(next.sms)
  gateway.value = structuredClone(next.gateway)
  failure.value = success.value = reason.value = ''
  stale.value = false
}
async function load() {
  loading.value = true
  failure.value = ''
  try {
    reset(await request<ProviderState>(path, undefined, undefined, controller.signal))
  } catch (error) {
    if (controller.signal.aborted) return
    failure.value = errorMessage(error)
    if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
  } finally { loading.value = false }
}
onMounted(load)
onUnmounted(() => {
  controller.abort()
  forget()
})
function choose(t: Template) {
  if (!sms.value || t.parameters.length !== 1) return
  sms.value.template_id = t.id
  sms.value.parameter = t.parameters[0]
  if (templateChanged.value) enabled.value = false
}
function review(test: boolean) {
  if (test && !reason.value.trim()) reason.value = sms.value ? 'بررسی اتصال پیامک' : 'بررسی حساب آزمایشی درگاه'
  checkPrivateReason()
  if (!ready.value || (test ? !canTest.value : !dirty.value)) return
  testing.value = test
  modal.value?.show()
}
async function save() {
  if (!ready.value || !saved.value || (testing.value ? !canTest.value : !dirty.value)) return
  const input = { confirmed: true, revision: saved.value.revision, reason: reason.value.trim() }
  pending.value = true
  failure.value = success.value = ''
  let denied = false
  try {
    const result = testing.value
      ? request<ProviderState>(path + '/test', input, props.csrf)
      : request<ProviderState>(path, { ...input, enabled: enabled.value, api_key: keyChanged.value ? secret.value?.value ?? '' : '',
        sms: proposed.value, gateway: gateway.value }, props.csrf)
    forget()
    const next = await result
    reset(next)
    if (!testing.value) success.value = 'تنظیمات سرویس ذخیره شد.'
    else if (next.last_test_result === 'ok') success.value = sms.value
      ? 'آزمون اتصال موفق بود. پیامکی ارسال نشد.' : 'اتصال به حساب آزمایشی موفق بود. پرداختی ساخته نشد.'
    else failure.value = gateway.value && next.last_test_result === 'validation_error'
      ? 'کلید مخفی آزمایشی و شناسه حساب را بررسی کنید.' : resultLabel(next.last_test_result)
  } catch (error) {
    forget()
    stale.value = uncertain(error) || error instanceof ApiError && error.status === 409
    denied = error instanceof ApiError && [401, 403].includes(error.status)
    failure.value = error instanceof ApiError && error.status === 409
      ? 'نسخه تنظیمات تغییر کرده یا آزمون دیگری در جریان است. وضعیت را دوباره بگیرید.' : operationError(error)
  } finally { pending.value = false }
  if (denied) emit('unauthorized')
  window.scrollTo(0, 0)
}
</script>

<template>
  <div v-if="failure" class="warning split flex-wrap mb-4" role="alert">
    {{ failure }}
    <button v-if="stale || !saved" class="btn white" :disabled="loading" @click="load"><RefreshCw />دریافت آخرین نسخه</button>
  </div>
  <div v-if="success && !dirty" class="success mb-4" role="status"><CircleCheck />{{ success }}</div>
  <p v-if="loading" role="status">دریافت تنظیمات سرویس…</p>
  <div v-else-if="saved" class="services">
    <form class="panel" autocomplete="off" @submit.prevent="review(false)">
      <div class="split pb-4 border-b border-line mb-4">
        <h2>{{ sms ? 'ارسال کد تایید' : 'درگاه پرداخت' }}</h2>
        <span class="pill neutral">نسخه {{ digits(saved.revision) }}</span>
      </div>
      <fieldset :disabled="pending || stale" class="grid gap-4">
        <label>سرویس مجاز<select class="field"><option>{{ service }}</option></select></label>
        <div class="split"><span>وضعیت کلید</span>
          <span class="pill" :class="{ neutral: !saved.configured }"><LockKeyhole />{{ saved.configured ? 'ثبت شده' : 'ثبت نشده' }}</span>
        </div>
        <label>{{ saved.configured ? 'کلید جدید' : 'کلید دسترسی' }}
          <input ref="secret" type="password" dir="ltr" maxlength="1024" autocomplete="new-password" class="field"
            :placeholder="saved.configured ? 'خالی بگذارید تا کلید قبلی حفظ شود' : ''" @input="changeKey" />
        </label>
        <label class="flex gap-2 items-center"><input v-model="enabled" type="checkbox"
          @change="!reason.trim() && (reason = ($event.target as HTMLInputElement).checked ? 'فعال کردن پیامک' : 'خاموش کردن پیامک')"
          :disabled="!enabled && !canEnable" />فعال باشد</label>
        <template v-if="sms">
          <p v-if="!enabled && !canEnable" class="hint">{{ testHint || (proposed?.template_id
            ? 'برای فعال کردن پیامک، بررسی اتصال باید موفق باشد.'
            : 'بررسی اتصال را بزنید، قالب تاییدشده را انتخاب و ذخیره کنید و دوباره اتصال را بررسی کنید.') }}</p>
          <h3 class="pt-4 border-t border-line">قالب و محدودیت پیامک</h3>
          <div v-if="saved.suggestion && !templateChanged && (saved.suggestion.id !== proposed?.template_id || saved.suggestion.parameters[0] !== proposed?.parameter)"
            class="p-4 bg-pale rounded-xl">
            <b>پیشنهاد قالب تاییدشده</b>
            <div class="detail"><span>شناسه قالب</span><bdi>{{ saved.suggestion.id }}</bdi></div>
            <div class="detail"><span>نام پارامتر</span><bdi>{{ saved.suggestion.parameters[0] }}</bdi></div>
            <button class="btn white" type="button" @click="choose(saved.suggestion)">استفاده از این قالب</button>
          </div>
          <div v-else-if="availableTemplates.length > 1">
            <label>قالب‌های تاییدشده<select class="field" value=""
              @change="choose(availableTemplates[Number(($event.target as HTMLSelectElement).value)])">
              <option disabled value="">انتخاب قالب</option>
              <option v-for="(item, i) in availableTemplates" :value="i" :key="item.id">{{ item.id }} · {{ item.parameters[0] }}</option>
            </select></label>
          </div>
          <div class="pair">
            <label>شناسه قالب پیامک<input v-model.number="sms.template_id" type="number" min="1" max="2147483647" class="field" @input="enabled = false" /></label>
            <label>نام پارامتر کد<input v-model.trim="sms.parameter" pattern="[a-zA-Z][a-zA-Z0-9_]{0,31}" required class="field" dir="ltr" @input="enabled = false" /></label>
            <label>اعتبار کد به ثانیه<input v-model.number="sms.ttl_seconds" type="number" min="60" max="900" required class="field" /></label>
            <label>فاصله ارسال به ثانیه<input v-model.number="sms.resend_seconds" type="number" min="30" max="900" required class="field" /></label>
            <label>تعداد تلاش<input v-model.number="sms.max_attempts" type="number" min="1" max="10" required class="field" /></label>
            <label>سقف ارسال در ساعت<input v-model.number="sms.hourly_limit" type="number" min="1" max="10" required class="field" /></label>
          </div>
          <p v-if="credentialsChanged || !saved.can_enable" class="hint">
            ابتدا تنظیمات را با سرویس خاموش ذخیره کنید. پس از بررسی موفق اتصال، سرویس را فعال کنید.
          </p>
        </template>
        <template v-if="gateway">
          <label>شناسه حساب پذیرنده<input v-model.trim="gateway.merchant" maxlength="64" pattern="[a-zA-Z0-9._\-]{1,64}" dir="ltr" class="field" /></label>
          <label>محیط<select v-model="gateway.environment" class="field">
            <option value="sandbox">آزمایشی</option><option value="live">عملیاتی</option>
          </select></label>
          <h3>نشانی‌های بازگشت</h3>
          <label>نشانی اعلام نتیجه پرداخت<input v-model.trim="gateway.callback_url" type="url" maxlength="2048" dir="ltr" class="field" /></label>
          <label>نشانی بازگشت کاربر<input v-model.trim="gateway.return_url" type="url" maxlength="2048" dir="ltr" class="field" /></label>
          <p class="warning">شناسه پذیرنده اختیاری است و باید با شناسه حساب درگاه مطابقت داشته باشد. بررسی حساب آزمایشی پرداختی ایجاد نمی‌کند. فعال‌سازی تا تکمیل تسویه در دسترس نیست.</p>
        </template>
        <label>دلیل تغییر یا آزمون<input v-model="reason" @input="checkPrivateReason" class="field" maxlength="160" required autocomplete="off" /></label>
        <p v-if="validation" role="alert" class="invalid">{{ validation }}</p>
        <div class="flex flex-wrap gap-2">
          <button type="submit" class="btn" :disabled="!dirty || !ready"><Check />مرور و ذخیره</button>
          <button type="button" class="btn white" @click="reset(saved)">انصراف</button>
        </div>
      </fieldset>
    </form>
    <section class="panel">
      <div class="split pb-4 border-b border-line mb-4">
        <h2>وضعیت سرویس</h2><span class="pill" :class="{ neutral: !saved.enabled }">{{ saved.enabled ? 'فعال' : 'خاموش' }}</span>
      </div>
      <div class="detail"><span>تنظیمات</span>
        <b>{{ !saved.configured || !saved.available ? 'ناقص' : saved.healthy ? 'سالم' : 'نیاز به بررسی' }}</b>
      </div>
      <div class="detail"><span>اتصال</span>
        <b>{{ saved.last_test_result === 'ok' ? 'موفق' : saved.last_test_result ? 'نیاز به بررسی' : 'بررسی نشده' }}</b>
      </div>
      <div class="detail"><span>آخرین آزمون</span><b>{{ saved.last_test_at ? stamp(saved.last_test_at) : 'انجام نشده' }}</b></div>
      <div class="detail"><span>نتیجه آزمون</span><b>{{ resultLabel(saved.last_test_result) }}</b></div>
      <div class="detail"><span>عملیات واقعی</span><b>{{ resultLabel(saved.last_operation_result) }}</b></div>
      <div v-if="saved.last_operation_at" class="detail"><span>زمان عملیات</span><b>{{ stamp(saved.last_operation_at) }}</b></div>
      <p v-if="saved.last_error && saved.last_error !== saved.last_test_result" class="warning">{{ resultLabel(saved.last_error) }}</p>
      <button class="btn white mt-4" :disabled="!canTest || loading || !!validation || !!testHint" @click="review(true)"><RefreshCw />بررسی اتصال</button>
      <p class="hint mt-2">{{ testHint || (sms ? 'آخرین تنظیمات ذخیره شده بررسی می‌شود. پیامکی ارسال نمی‌شود.' : 'فقط وضعیت حساب آزمایشی بررسی می‌شود.') }}</p>
      <details class="mt-5 pt-4 border-t border-line">
        <summary class="cursor-pointer font-semibold">تاریخچه تغییرات</summary>
        <p v-if="!saved.history.length" class="hint mt-3">تغییری ثبت نشده است.</p>
        <div v-for="entry in saved.history" :key="entry.revision" class="py-3 border-b border-line">
          <b>نسخه {{ digits(entry.revision) }}</b> · {{ stamp(entry.at) }}
          <p>{{ entry.reason }}</p>
          <small>{{ entry.enabled ? 'فعال' : 'خاموش' }} · {{ entry.key_changed ? 'کلید تغییر کرد' : 'بدون تغییر کلید' }}</small>
          <p v-if="entry.test_result">{{ resultLabel(entry.test_result) }}</p>
        </div>
      </details>
    </section>
    <Confirmation ref="modal" :title="testing ? 'بررسی اتصال' : 'ثبت تنظیمات سرویس'"
      :action="testing ? 'تایید آزمون' : 'تایید و ذخیره'" :pending="pending" :reason="reason" @confirm="save">
      <div class="detail"><span>سرویس</span><bdi>{{ service }}</bdi></div>
      <div class="detail"><span>نسخه ذخیره شده</span><b>{{ digits(saved.revision) }}</b></div>
      <p v-if="testing" class="py-3">{{ sms ? 'اتصال و وضعیت قالب بررسی می‌شود. پیامکی ارسال نمی‌شود.' : 'فقط حساب آزمایشی بررسی می‌شود. پرداختی ساخته نمی‌شود.' }}</p>
      <template v-else>
        <div class="detail"><span>کلید</span><b>{{ keyChanged ? 'کلید جدید' : 'بدون تغییر' }}</b></div>
        <div v-if="gateway" class="detail"><span>محیط</span><b>{{ gateway.environment === 'live' ? 'عملیاتی' : 'آزمایشی' }}</b></div>
        <div v-if="sms" class="detail"><span>شناسه قالب</span><bdi>{{ sms.template_id || 'تعیین نشده' }}</bdi></div>
        <div class="detail"><span>وضعیت</span><b>{{ enabled ? 'فعال' : 'خاموش' }}</b></div>
      </template>
    </Confirmation>
  </div>
</template>

<style scoped>
.services { display: grid; grid-template-columns: minmax(0,1.13fr) minmax(0,1fr); gap: 20px; align-items: start; }
.pair { display: grid; gap: 16px; grid-template-columns: repeat(2,minmax(0,1fr)); }
@media(max-width: 850px) { .services { grid-template-columns: minmax(0,1fr); } }
@media(max-width: 400px) { .pair { grid-template-columns: minmax(0,1fr); } }
</style>
