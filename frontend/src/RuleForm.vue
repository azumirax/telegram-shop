<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { ArrowDown, ArrowUp, Check, CircleCheck, Clock3, Plus, RefreshCw, Send, ShieldCheck, Trash2, X } from '@lucide/vue'
import Confirmation from './Confirmation.vue'
import ReasonField from './ReasonField.vue'
import { ApiError, errorMessage, request } from './api'
import { amount, diff, methodNames, money, operationError, periods, rulesIssue, startTime, uncertain,
  type Policy, type Rules } from './business'
import { digits, validReason } from './model'

const props = defineProps<{ tab: 'auth' | 'channels' | 'methods' | 'kyc'; csrf: string; botUrl: string }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const modal = ref<InstanceType<typeof Confirmation>>()
const previous = shallowRef<Policy>()
const form = ref<Rules>()
const loading = ref(false), stale = ref(false), saved = ref(false)
const reason = ref(''), failure = ref(''), start = ref('')
const values = ref({ phone_limit: '', full_limit: '', minimum: '', maximum: '' })
const active = computed(() => form.value?.channels.filter(c => c.active) ?? [])
const signals = new AbortController()
onUnmounted(() => signals.abort())
function reset(policy: Policy) {
  previous.value = policy
  form.value = structuredClone(policy.rules)
  start.value = startTime(policy.rules.day_start_minutes)
  for (const key of Object.keys(values.value) as (keyof typeof values.value)[])
    values.value[key] = String(policy.rules[key] ?? '')
  reason.value = failure.value = ''
  stale.value = saved.value = false
}
function unauthorized(error: unknown) {
  if (error instanceof ApiError && [401, 403].includes(error.status)) emit('unauthorized')
}
async function load() {
  loading.value = true
  failure.value = ''
  try {
    reset(await request<Policy>('rules', undefined, undefined, signals.signal))
  } catch (error) {
    if (signals.signal.aborted) return
    failure.value = errorMessage(error)
    unauthorized(error)
  } finally { loading.value = false }
}
onMounted(load)
const proposed = computed<Rules | undefined>(() => {
  if (!form.value) return
  const [h, m] = start.value.split(':').map(Number)
  const r = form.value
  return { ...r, support: r.support?.trim() || null, day_start_minutes: h * 60 + m,
    phone_limit: amount(values.value.phone_limit) ?? NaN, full_limit: amount(values.value.full_limit) ?? NaN,
    minimum: amount(values.value.minimum), maximum: amount(values.value.maximum),
    invoice_minutes: r.invoice_minutes || null, sms: { ...r.sms, template_id: r.sms.template_id || null } }
})
const issue = computed(() => proposed.value ? rulesIssue(proposed.value) : '')
const dirty = computed(() => JSON.stringify(previous.value?.rules) !== JSON.stringify(proposed.value))
const changes = computed(() => previous.value && proposed.value ? diff(previous.value.rules, proposed.value) : [])
const ready = computed(() => dirty.value && !issue.value && !stale.value && validReason(reason.value) && !pending.value)
function move(index: number, step: number) {
  const list = form.value!.channels
  list.splice(index + step, 0, ...list.splice(index, 1))
}
async function save() {
  if (!ready.value || !proposed.value || !previous.value) return
  pending.value = true
  failure.value = ''
  let denied = false
  try {
    const policy = await request<Policy>('rules', {
      rules: proposed.value, revision: previous.value.revision, reason: reason.value.trim(), confirmed: true,
    }, props.csrf)
    reset(policy)
    saved.value = true
  } catch (error) {
    failure.value = operationError(error)
    stale.value = uncertain(error) || error instanceof ApiError && error.status === 409
    denied = error instanceof ApiError && [401, 403].includes(error.status)
  } finally { pending.value = false }
  if (denied) emit('unauthorized')
  window.scrollTo(0, 0)
}
</script>

<template>
  <div v-if="failure" class="warning mb-4 split flex-wrap" role="alert">
    {{ failure }}
    <button v-if="stale || !form" class="btn white" :disabled="loading" @click="load">
      <RefreshCw />دریافت آخرین نسخه
    </button>
  </div>
  <p v-if="loading" role="status">دریافت تنظیمات…</p>
  <template v-else-if="form && previous">
    <div v-if="saved && !dirty" class="success mb-4" role="status"><CircleCheck />تغییرات ذخیره شد.</div>
    <form class="rules" @submit.prevent="ready && modal?.show()">
      <template v-if="tab === 'kyc'">
        <template v-if="form.kyc">
          <fieldset class="grid gap-5 min-w-0" :disabled="pending || stale">
            <section class="panel">
              <div class="split border-b border-line pb-4 mb-4"><h2>مهلت نگهداری</h2><Clock3 /></div>
              <div class="pair">
                <label v-for="(label, key) in periods" :key="key">{{ label }}
                  <input v-model.number="form.kyc[key]" type="number" min="1" :max="key.endsWith('_hours') ? 168 : 30"
                    required class="field" />
                </label>
              </div>
            </section>
            <section class="panel">
              <div class="split flex-wrap border-b border-line pb-4 mb-4">
                <h2>معیارهای تطبیق</h2>
                <button type="button" class="btn white" :disabled="form.kyc.checks.length >= 8"
                  @click="form.kyc.checks.push('')"><Plus />افزودن معیار</button>
              </div>
              <div v-for="(_, i) in form.kyc.checks" :key="i" class="flex items-center gap-2 mb-3">
                <textarea v-model="form.kyc.checks[i]" rows="2" class="field" required
                  :aria-label="'معیار ' + digits(i + 1)"></textarea>
                <button type="button" :aria-label="'حذف معیار ' + digits(i + 1)" class="p-2 text-brand disabled:opacity-30"
                  :disabled="form.kyc.checks.length === 1" @click="form.kyc.checks.splice(i, 1)"><X /></button>
              </div>
            </section>
          </fieldset>
          <fieldset :disabled="pending || stale" class="panel">
            <div class="split border-b border-line pb-4 mb-4"><h2>ثبت تغییرات</h2><ShieldCheck /></div>
            <p>مهلت و شرایط پرونده‌های قبلی حفظ می‌شوند.</p>
            <ReasonField v-model="reason" />
            <p v-if="issue" class="invalid mt-4" role="alert">{{ issue }}</p>
            <div class="actions">
              <button type="submit" class="btn" :disabled="!ready"><Check />مرور و ذخیره</button>
              <button type="button" class="btn white" @click="reset(previous)">انصراف</button>
            </div>
            <a v-if="botUrl" class="btn white mt-4" :href="botUrl" target="_blank" rel="noopener noreferrer">
              <Send />ویرایش پیام‌ها در ربات
            </a>
          </fieldset>
        </template>
        <p v-else class="warning" role="alert">تنظیمات احراز کامل در دسترس نیست.</p>
      </template>
      <fieldset v-else :disabled="pending || stale" class="panel grid gap-5">
        <template v-if="tab === 'channels'">
          <div class="split"><h2>کانال‌های اجباری</h2><span class="pill">{{ digits(active.length) }} فعال</span></div>
          <div v-for="(channel, i) in form.channels" :key="i" class="grid gap-3 border-t border-line pt-4">
            <div class="split">
              <h3>کانال {{ digits(i + 1) }}</h3>
              <div class="flex gap-3">
                <button type="button" class="p-2 disabled:opacity-30" aria-label="بالاتر" :disabled="i === 0" @click="move(i, -1)"><ArrowUp /></button>
                <button type="button" class="p-2 disabled:opacity-30" aria-label="پایین‌تر" :disabled="i + 1 === form.channels.length" @click="move(i, 1)"><ArrowDown /></button>
                <button type="button" aria-label="حذف کانال" class="invalid p-2" @click="form.channels.splice(i, 1)"><Trash2 /></button>
              </div>
            </div>
            <label>عنوان کانال<input v-model.trim="channel.title" class="field" maxlength="40" required /></label>
            <label>شناسه عددی کانال<input v-model.number="channel.chat_id" type="number" dir="ltr" max="-1" class="field" required /></label>
            <label>لینک عضویت<input v-model.trim="channel.url" type="url" dir="ltr" placeholder="https://t.me/…" class="field" required /></label>
            <label class="flex items-center gap-2"><input v-model="channel.active" type="checkbox" />عضویت در این کانال الزامی است.</label>
          </div>
          <button type="button" class="btn white justify-self-start" :disabled="form.channels.length >= 10"
            @click="form.channels.push({ title: '', url: '', chat_id: 0, active: false })"><Plus />افزودن کانال</button>
        </template>
        <template v-else-if="tab === 'auth'">
          <div class="split flex-wrap"><h2>سقف واریز روزانه</h2><span class="pill neutral">مبالغ به تومان</span></div>
          <div class="pair">
            <label>تایید شماره<input v-model="values.phone_limit" inputmode="numeric" class="field" /></label>
            <label>احراز کامل<input v-model="values.full_limit" inputmode="numeric" class="field" /></label>
          </div>
          <label>شروع روز به وقت تهران<input v-model="start" type="time" class="field" required /></label>
          <h2 class="pt-4 border-t border-line">پیامک تایید شماره <bdi>SMS.ir</bdi></h2>
          <div class="pair">
            <label>اعتبار کد به ثانیه<input v-model.number="form.sms.ttl_seconds" type="number" min="60" max="900" required class="field" /></label>
            <label>فاصله ارسال به ثانیه<input v-model.number="form.sms.resend_seconds" type="number" min="30" max="900" required class="field" /></label>
            <label>تعداد تلاش<input v-model.number="form.sms.max_attempts" type="number" min="1" max="10" required class="field" /></label>
            <label>سقف ارسال در ساعت<input v-model.number="form.sms.hourly_limit" type="number" min="1" max="10" required class="field" /></label>
            <label>شناسه قالب پیامک<input v-model.number="form.sms.template_id" type="number" min="1" max="2147483647" class="field" /></label>
            <label>نام پارامتر کد<input v-model.trim="form.sms.parameter" pattern="[a-zA-Z][a-zA-Z0-9_]{0,31}" required class="field" dir="ltr" /></label>
          </div>
          <label>لینک پشتیبانی<input v-model.trim="form.support" type="url" class="field" placeholder="https://t.me/…" dir="ltr" /></label>
        </template>
        <template v-else>
          <h2>روش‌های شارژ</h2>
          <label v-for="(title, key) in methodNames" :key="key" class="flex items-center gap-2">
            <input v-model="form.methods" :value="key" type="checkbox" />{{ title }}
          </label>
          <h3 class="pt-4 border-t border-line">محدوده شارژ به تومان</h3>
          <div class="pair">
            <label>حداقل مبلغ<input v-model="values.minimum" inputmode="numeric" class="field" /></label>
            <label>حداکثر مبلغ<input v-model="values.maximum" inputmode="numeric" class="field" /></label>
          </div>
          <label>مهلت پرداخت به دقیقه<input v-model.number="form.invoice_minutes" type="number" min="1" max="1440" class="field" /></label>
          <label class="flex items-center gap-2"><input v-model="form.notify_owner" type="checkbox" />ارسال رسید جدید برای مالک در تلگرام</label>
        </template>
        <p v-if="issue" class="invalid" role="alert">{{ issue }}</p>
        <div class="border-t border-line">
          <ReasonField v-model="reason" />
          <div class="actions">
            <button type="submit" class="btn" :disabled="!ready"><Check />ذخیره تغییرات</button>
            <button type="button" class="btn white" @click="reset(previous)">انصراف</button>
          </div>
        </div>
      </fieldset>
      <section v-if="tab !== 'kyc'" class="panel">
        <template v-if="tab === 'channels'">
          <h2>نمایش در ربات</h2>
          <div v-if="active.length" class="sample mt-4">
            <p class="bg-white rounded-xl p-3 text-ink">برای ادامه عضو این {{ active.length > 1 ? 'کانال‌ها' : 'کانال' }} شو</p>
            <div v-for="c in active" :key="c.chat_id">عضویت در {{ c.title }}</div>
            <div>بررسی عضویت</div>
          </div>
          <p v-else class="mt-4">اکنون عضویت در هیچ کانالی الزامی نیست.</p>
          <p class="mt-4 text-sm">ربات باید امکان بررسی عضویت را در همه کانال‌های فعال داشته باشد.</p>
        </template>
        <template v-else-if="tab === 'auth' && proposed">
          <h2>سقف هر سطح</h2>
          <div v-if="!issue">
            <div class="detail"><span>تایید شماره</span><b>{{ money(proposed.phone_limit) }}</b></div>
            <div class="detail"><span>احراز کامل</span><b>{{ money(proposed.full_limit) }}</b></div>
          </div>
          <p class="mt-4 text-sm">مجموع واریزهای امروز و درخواست‌های در انتظار بررسی از سقف هر سطح کم می‌شود.</p>
        </template>
        <template v-else>
          <h2>بررسی واریز</h2>
          <div class="detail"><span>بررسی رسید</span><b>مالک</b></div>
          <div class="detail"><span>درگاه</span><b>استعلام از سرور</b></div>
          <p class="mt-4 text-sm">مشخصات کارت مقصد و اتصال به درگاه در تنظیمات خصوصی سرور نگهداری می‌شوند.</p>
        </template>
      </section>
      <Confirmation ref="modal" title="تغییرات ذخیره شوند؟" action="تایید و ذخیره" :pending="pending" :reason="reason" @confirm="save">
        <div v-for="change in changes" :key="change.name" class="detail flex-wrap">
          <span>{{ change.name }}</span><div>{{ change.before }} ← <b>{{ change.after }}</b></div>
        </div>
        <p v-if="tab === 'channels' || form.support !== previous.rules.support" class="text-sm pt-3">
          شناسه‌ها و لینک‌های وارد شده را بررسی کنید. تغییرات بلافاصله اعمال می‌شوند.
        </p>
      </Confirmation>
    </form>
  </template>
</template>

<style scoped>
.rules { display: grid; grid-template-columns: minmax(0,1fr) min(370px,38%); gap: 20px; align-items: start; }
.pair { display: grid; gap: 16px; grid-template-columns: repeat(2,minmax(0,1fr)); }
.sample { background: linear-gradient(125deg,#e4efd7,#d4ebe6); padding: 18px 12px; border-radius: 12px; }
.sample div { text-align: center; padding: 8px; margin-top: 5px; background: #267fca; color: white; border-radius: 9px; }
@media(max-width: 760px) { .rules { grid-template-columns: minmax(0,1fr); } }
@media(max-width: 400px) { .pair { grid-template-columns: minmax(0,1fr); } }
</style>
