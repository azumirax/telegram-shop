<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { Check, Link2, LockKeyhole, RefreshCw } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import ReasonField from './ReasonField.vue'
import StatusToast from './StatusToast.vue'
import { ApiError, errorMessage, request } from './api'
import { operationError, stamp, uncertain, type Rules } from './business'
import { digits, validReason } from './model'
import { activationHint, credentialError, environmentName, gatewayEndpoints, resultLabel, type Credential, type Environment, type ProviderName,
  type ProviderState, type Template } from './providers'

const props = defineProps<{ name: ProviderName; csrf: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const sms = ref<Rules['sms'] | null>(null)
const saved = shallowRef<ProviderState>()
const gateway = computed(() => saved.value?.gateway)
const mode = computed(() => gateway.value?.environment ?? 'sandbox')
const modeName = computed(() => environmentName(mode.value))
const switching = computed(() => !!gateway.value && mode.value !== saved.value?.selected_environment)
const productionLocked = computed(() => mode.value === 'production' && !saved.value?.production_allowed)
const form = ref<HTMLFormElement>()
const toast = ref<InstanceType<typeof StatusToast>>()
const invalidKey = ref(''), privateReason = ref(false)
const changed = ref<Record<Credential, boolean>>({ api_key: false, return_secret: false, webhook_secret: false })
const enabled = ref(false), testing = ref(false), loading = ref(false), stale = ref(false)
const failure = ref(''), reason = ref('')
const modal = ref<InstanceType<typeof Confirmation>>()
const service = props.name === 'sms' ? 'SMS.ir' : 'بزن به کارت'
const path = 'providers/' + props.name
const controller = new AbortController()
const endpoints = gatewayEndpoints(window.location.origin)
const copied = ref(''), selected = ref('')
const credentials = computed(() => gateway.value ? [
  { id: 'api_key', label: 'کلید مخفی ' + modeName.value, prefix: mode.value === 'sandbox' ? 'sk_test_…' : 'ثبت محرمانه', configured: saved.value?.configured },
  { id: 'return_secret', label: 'راز بازگشت مشتری', prefix: 'rds_…', configured: saved.value?.return_configured },
  { id: 'webhook_secret', label: 'راز وب‌هوک', prefix: 'whsec_…', configured: saved.value?.webhook_configured },
] as const : [
  { id: 'api_key', label: saved.value?.configured ? 'کلید جدید' : 'کلید دسترسی',
    prefix: saved.value?.configured ? 'خالی بگذارید تا کلید قبلی حفظ شود' : '', configured: saved.value?.configured },
] as const)
const proposed = computed(() => sms.value && { ...sms.value, template_id: sms.value.template_id || null })
const templateChanged = computed(() => proposed.value?.template_id !== saved.value?.sms?.template_id ||
  sms.value?.parameter !== saved.value?.sms?.parameter)
const credentialsChanged = computed(() => Object.values(changed.value).some(Boolean) || templateChanged.value)
const dirty = computed(() => saved.value && (switching.value || credentialsChanged.value || enabled.value !== saved.value.enabled ||
  JSON.stringify(proposed.value) !== JSON.stringify(saved.value.sms)))
const configured = computed(() => credentials.value.every(field => field.configured))
const canEnable = computed(() => saved.value?.can_enable && configured.value && !credentialsChanged.value &&
  !switching.value && !productionLocked.value &&
  (sms.value ? !!proposed.value?.template_id : saved.value.limits_ready && !!gateway.value?.merchant))
const availableTemplates = computed(() => saved.value?.templates.filter(t => t.parameters.length === 1) ?? [])
const validation = computed(() => {
  if (credentialsChanged.value && !saved.value?.encryption_ready) return 'کلیدهای داخلی سرور آماده نیستند.'
  if (invalidKey.value) return invalidKey.value
  if (privateReason.value)
    return 'اطلاعات خصوصی را در دلیل تغییر ننویسید.'
  if (dirty.value && enabled.value && !canEnable.value) return 'ابتدا سرویس را خاموش ذخیره کنید و اتصال را دوباره بررسی کنید.'
  return ''
})
const ready = computed(() => !pending.value && !loading.value && !stale.value && !validation.value && saved.value)
const canSave = computed(() => ready.value && dirty.value && validReason(reason.value))
const canTest = computed(() => ready.value && !testHint.value)
const testHint = computed(() => {
  if (stale.value) return 'آخرین نسخه تنظیمات را دریافت کنید.'
  if (dirty.value) return 'ابتدا تغییرات را ذخیره کنید یا انصراف بزنید.'
  if (!saved.value?.configured) return 'ابتدا کلید را وارد و ذخیره کنید.'
  if (!saved.value.available) return 'کلیدهای داخلی سرور آماده نیستند.'
  return ''
})
const enableHint = computed(() => {
  if (!saved.value || enabled.value || canEnable.value) return ''
  if (productionLocked.value) return 'پرداخت عملیاتی در این استقرار بسته است.'
  if (switching.value) return 'ابتدا تغییر محیط را ذخیره کنید.'
  if (credentialsChanged.value) return 'اطلاعات جدید را با سرویس خاموش ذخیره کنید و دوباره اتصال را بررسی کنید.'
  return activationHint(saved.value)
})
// Read credentials only from the password fields. Only presence flags enter Vue state.
function credentialInput(id: Credential) {
  return form.value?.elements.namedItem(id) as HTMLInputElement | null
}
function forget() {
  for (const { id } of credentials.value) {
    const field = credentialInput(id)
    if (field) field.value = ''
    changed.value[id] = false
  }
  invalidKey.value = ''
  privateReason.value = false
}
function checkPrivateReason() {
  privateReason.value = /(?:rds_|whsec_|[sr]k_)/.test(reason.value) ||
    credentials.value.some(({ id }) => {
      const value = credentialInput(id)?.value
      return !!value && reason.value.includes(value)
    })
}
function changeKey() {
  invalidKey.value = ''
  for (const { id } of credentials.value) {
    const value = credentialInput(id)?.value ?? ''
    changed.value[id] = !!value
    invalidKey.value ||= credentialError(props.name, id, value, mode.value)
  }
  if (credentialsChanged.value) enabled.value = false
  if (!dirty.value) reason.value = ''
  checkPrivateReason()
}
async function copyAddress(url: string) {
  copied.value = selected.value = ''
  try {
    await navigator.clipboard.writeText(url)
    copied.value = url
  } catch {
    const node = document.getElementById(url)
    if (!node) return
    window.getSelection()?.selectAllChildren(node)
    selected.value = url
  }
}
function reset(next: ProviderState) {
  if (next.name !== props.name) throw new Error('Unexpected service')
  forget()
  saved.value = next
  enabled.value = next.enabled
  sms.value = structuredClone(next.sms)
  failure.value = reason.value = ''
  toast.value?.show('')
  stale.value = false
}
async function load(environment?: Environment) {
  if (pending.value || loading.value) return
  loading.value = true
  failure.value = ''
  try {
    const uri = environment ? path + '?environment=' + environment : path
    const next = await request<ProviderState>(uri, undefined, undefined, controller.signal)
    if (environment && (next.gateway?.environment !== environment || next.revision !== saved.value?.revision)) {
      stale.value = true
      failure.value = 'نسخه تنظیمات تغییر کرده است. وضعیت را دوباره بگیرید.'
      return
    }
    reset(next)
  } catch (error) {
    if (controller.signal.aborted) return
    failure.value = errorMessage(error)
    if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
  } finally { loading.value = false }
}
function selectMode(event: Event) {
  const value = (event.target as HTMLSelectElement).value
  if (value !== 'sandbox' && value !== 'production') return
  forget()
  void load(value)
}
onMounted(() => load())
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
  changeKey()
  if (test ? !canTest.value : !canSave.value) return
  testing.value = test
  modal.value?.show()
}
async function save() {
  if (!saved.value || (testing.value ? !canTest.value : !canSave.value)) return
  const input = { confirmed: true, revision: saved.value.revision, reason: testing.value ? '' : reason.value.trim() }
  pending.value = true
  failure.value = ''
  let denied = false
  try {
    const result = testing.value
      ? request<ProviderState>(path + '/test', input, props.csrf)
      : request<ProviderState>(path, { ...input, enabled: enabled.value, sms: proposed.value,
        gateway: gateway.value ? { merchant: gateway.value.merchant, environment: mode.value } : null,
        ...Object.fromEntries(credentials.value.map(({ id }) => [id, credentialInput(id)?.value ?? ''])),
      }, props.csrf)
    forget()
    const next = await result
    reset(next)
    if (!testing.value) toast.value?.show('تنظیمات سرویس ذخیره شد.')
    else if (next.last_test_result === 'ok') toast.value?.show(sms.value
      ? 'آزمون اتصال موفق بود. پیامکی ارسال نشد.' : 'اتصال به حساب ' + modeName.value + ' موفق بود. پرداختی ساخته نشد.')
    else if (sms.value && next.connected) toast.value?.show('اتصال برقرار است. پیامکی ارسال نشد.')
    else failure.value = gateway.value && next.last_test_result === 'validation_error'
      ? 'کلید مخفی و شناسه حساب را بررسی کنید.' : resultLabel(next.last_test_result)
  } catch (error) {
    // A failed secret rotation must not turn into a subsequent disable-only write.
    reset(saved.value)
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
    <button v-if="stale || !saved" class="btn white" :disabled="loading" @click="load()"><RefreshCw />دریافت آخرین نسخه</button>
  </div>
  <StatusToast ref="toast" />
  <p v-if="loading" role="status">دریافت تنظیمات سرویس…</p>
  <div v-else-if="saved" class="services">
    <form ref="form" class="panel" autocomplete="off" @submit.prevent="review(false)">
      <div class="split pb-4 border-b border-line mb-4">
        <h2>{{ sms ? 'ارسال کد تایید' : 'درگاه پرداخت' }}</h2>
        <span class="pill neutral">{{ dirty ? 'ذخیره نشده' : 'نسخه ' + digits(saved.config_revision) }}</span>
      </div>
      <fieldset :disabled="pending || stale" class="grid gap-4">
        <div :class="{ pair: gateway }">
          <label>سرویس مجاز<select class="field" disabled><option>{{ service }}</option></select></label>
          <label v-if="gateway">محیط<select class="field" :value="mode" @change="selectMode"
            :disabled="credentialsChanged || enabled !== saved.enabled" :aria-describedby="dirty ? 'mode-hint' : undefined">
            <option value="sandbox">آزمایشی</option><option value="production">عملیاتی</option>
          </select></label>
        </div>
        <p v-if="gateway && dirty" id="mode-hint" :class="switching ? 'warning' : 'hint'">
          {{ switching ? 'با ذخیره محیط جدید، درگاه خاموش می‌ماند. پرداخت‌های باز با تنظیمات قبلی پیگیری می‌شوند.'
            : 'برای تغییر محیط، ابتدا تغییرات را ذخیره کنید یا انصراف بزنید.' }}
        </p>
        <label v-if="gateway">شناسه حساب پذیرنده <small class="hint font-normal">از بررسی حساب</small>
          <input readonly class="field" :value="gateway.merchant" dir="auto" placeholder="پس از بررسی موفق ثبت می‌شود" />
        </label>
        <div v-else class="split"><span>وضعیت کلید</span>
          <span class="pill" :class="{ neutral: !saved.configured }"><LockKeyhole />{{ saved.configured ? 'ثبت شده' : 'ثبت نشده' }}</span>
        </div>
        <label v-for="field in credentials" :key="field.id">
          <span class="split flex-wrap">{{ field.label }}
            <span v-if="gateway" class="pill" :class="{ neutral: !field.configured }">
              <LockKeyhole />{{ field.configured ? 'ثبت شده' : 'ثبت نشده' }}
            </span>
          </span>
          <input :id="field.id" :aria-label="field.label" type="password" dir="ltr" maxlength="1024"
            autocomplete="new-password" class="field" :placeholder="field.prefix" @input="changeKey" />
        </label>
        <small v-if="gateway" class="hint">برای حفظ اطلاعات قبلی، فیلدهای محرمانه را خالی بگذارید.</small>
        <div>
          <div class="split flex-wrap">
            <label class="flex gap-2 items-center"><input v-model="enabled" type="checkbox" :disabled="!enabled && !canEnable"
              :aria-describedby="enableHint ? 'enable-hint' : undefined" />{{ sms ? 'فعال باشد' : 'درگاه ' + modeName + ' فعال باشد' }}</label>
            <button v-if="enableHint" type="button" class="why" aria-describedby="enable-hint"
              @click="toast?.show(enableHint)">چرا غیرفعال است؟</button>
          </div>
          <p v-if="enableHint" class="hint mt-2" id="enable-hint">{{ enableHint }}</p>
        </div>
        <template v-if="sms">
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
        </template>
        <ReasonField v-if="dirty" v-model="reason" @update:model-value="checkPrivateReason" />
        <p v-if="validation" role="alert" class="invalid">{{ validation }}</p>
        <div class="flex flex-wrap gap-2">
          <button type="submit" class="btn" :disabled="!canSave"><Check />مرور و ذخیره</button>
          <button type="button" class="btn white" @click="switching ? load() : reset(saved)">انصراف</button>
        </div>
      </fieldset>
    </form>
    <div class="grid gap-5">
    <section class="panel">
      <div class="split pb-4 border-b border-line mb-4">
        <h2>وضعیت سرویس</h2><span class="pill" :class="{ neutral: !saved.enabled }">{{ saved.enabled ? 'فعال' : 'خاموش' }}</span>
      </div>
      <div v-if="gateway" class="detail"><span>محیط</span><b>{{ modeName }}</b></div>
      <div v-if="switching && saved.selected_environment" class="detail"><span>محیط ذخیره شده</span><b>{{ environmentName(saved.selected_environment) }}</b></div>
      <div class="detail"><span>تنظیمات</span>
        <b>{{ !configured || !saved.available ? 'ناقص' : saved.healthy && saved.can_enable ? 'آماده' : 'نیاز به بررسی' }}</b>
      </div>
      <div class="detail"><span>اتصال</span>
        <b>{{ saved.connected ? 'موفق' : saved.last_test_result ? 'نیاز به بررسی' : 'بررسی نشده' }}</b>
      </div>
      <div v-if="sms && saved.template_count !== null" class="detail"><span>تعداد قالب‌ها</span><b>{{ digits(saved.template_count) }}</b></div>
      <div v-if="sms && saved.connected" class="detail"><span>قالب پیامک</span>
        <b>{{ saved.last_test_result === 'ok' ? 'تایید شده' : resultLabel(saved.last_test_result) }}</b>
      </div>
      <div class="detail"><span>آخرین آزمون</span><b>{{ saved.last_test_at ? stamp(saved.last_test_at) : 'انجام نشده' }}</b></div>
      <div v-if="saved.last_test_result && !saved.connected" class="detail"><span>نتیجه آزمون</span><b>{{ resultLabel(saved.last_test_result) }}</b></div>
      <div class="detail"><span>{{ gateway ? 'عملیات ' + modeName : 'عملیات واقعی' }}</span><b>{{ resultLabel(saved.last_operation_result) }}</b></div>
      <div v-if="saved.last_operation_at" class="detail"><span>زمان عملیات</span><b>{{ stamp(saved.last_operation_at) }}</b></div>
      <p v-if="saved.last_error && saved.last_error !== saved.last_test_result" class="warning">{{ resultLabel(saved.last_error) }}</p>
      <div class="split flex-wrap mt-4">
        <button class="btn white" :disabled="!canTest" :aria-describedby="testHint ? 'test-hint' : undefined"
          @click="review(true)"><RefreshCw />بررسی اتصال</button>
        <button v-if="testHint" class="why" aria-describedby="test-hint"
          @click="toast?.show(testHint)">چرا غیرفعال است؟</button>
      </div>
      <p class="hint mt-2" id="test-hint">{{ testHint || (sms ? 'آخرین تنظیمات ذخیره شده بررسی می‌شود. پیامکی ارسال نمی‌شود.' : 'فقط حساب بررسی می‌شود. پرداختی ساخته نمی‌شود.') }}</p>
    </section>
    <section class="panel">
      <template v-if="gateway">
        <h2 class="pb-4 border-b border-line">نشانی‌های درگاه</h2>
        <div v-for="endpoint in endpoints" :key="endpoint.url" class="mt-4">
          <div class="split flex-wrap">
            <b>{{ endpoint.label }}</b>
            <button class="copy" @click="copyAddress(endpoint.url)">
              <Link2 />{{ copied === endpoint.url ? 'کپی شد' : selected === endpoint.url ? 'انتخاب شد' : 'کپی نشانی' }}
            </button>
          </div>
          <code :id="endpoint.url" dir="ltr" class="block bg-pale rounded-lg px-3 py-2 text-[13px] select-all mt-1">{{ endpoint.url }}</code>
        </div>
      </template>
      <details :class="{ 'mt-5 pt-4 border-t border-line': gateway }">
        <summary class="cursor-pointer font-semibold">تاریخچه تغییرات</summary>
        <p v-if="!saved.history.length" class="hint mt-3">تغییری ثبت نشده است.</p>
        <div v-for="entry in saved.history" :key="entry.revision" class="py-3 border-b border-line">
          <b>نسخه {{ digits(entry.revision) }}</b> · {{ stamp(entry.at) }}
          <p v-if="entry.reason">{{ entry.reason }}</p>
          <small v-if="entry.environment">{{ environmentName(entry.environment) }} · </small>
          <small>{{ entry.enabled ? 'فعال' : 'خاموش' }} · {{ entry.key_changed ? 'کلید تغییر کرد' : 'بدون تغییر کلید' }}</small>
          <p v-if="entry.test_result">{{ resultLabel(entry.test_result) }}</p>
        </div>
      </details>
    </section>
    </div>
    <Confirmation ref="modal" :title="testing ? 'بررسی اتصال' : 'ثبت تنظیمات سرویس'"
      :action="testing ? 'تایید آزمون' : 'تایید و ذخیره'" :pending="pending" :reason="privateReason || testing ? '' : reason" @confirm="save">
      <div class="detail"><span>سرویس</span><bdi>{{ service }}</bdi></div>
      <div v-if="gateway" class="detail"><span>محیط</span><b>{{ modeName }}</b></div>
      <div class="detail"><span>نسخه ذخیره شده</span><b>{{ digits(saved.config_revision) }}</b></div>
      <p v-if="testing" class="py-3">{{ sms ? 'اتصال و وضعیت قالب بررسی می‌شود. پیامکی ارسال نمی‌شود.' : 'فقط حساب بررسی می‌شود. پرداختی ساخته نمی‌شود.' }}</p>
      <template v-else>
        <div v-for="field in credentials" :key="field.id" class="detail">
          <span>{{ field.label }}</span><b>{{ changed[field.id] ? 'جدید' : 'بدون تغییر' }}</b>
        </div>
        <div v-if="sms" class="detail"><span>شناسه قالب</span><bdi>{{ sms.template_id || 'تعیین نشده' }}</bdi></div>
        <div class="detail"><span>وضعیت</span><b>{{ enabled ? 'فعال' : 'خاموش' }}</b></div>
      </template>
    </Confirmation>
  </div>
</template>

<style scoped>
.services { display: grid; grid-template-columns: minmax(0,1.13fr) minmax(0,1fr); gap: 20px; align-items: start; }
.pair { display: grid; gap: 16px; grid-template-columns: repeat(2,minmax(0,1fr)); }
.copy { display: inline-flex; align-items: center; gap: 6px; padding: 7px; color: var(--color-brand); font-size: 13px; font-weight: 650; }
.copy svg { width: 16px; }
@media(max-width: 850px) { .services { grid-template-columns: minmax(0,1fr); } }
@media(max-width: 400px) { .pair { grid-template-columns: minmax(0,1fr); } }
</style>
