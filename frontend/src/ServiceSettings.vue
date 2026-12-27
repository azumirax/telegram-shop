<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import Confirmation from './Confirmation.vue'
import { ApiError, request } from './api'
import { stamp } from './business'
import { validReason } from './model'
import { denied, failureText } from './ton'
import { access, changes, draft, fields, number, pricing, providers, services, validate,
  type Change, type Report, type Service, type Snapshot, type Status, type Terms } from './services'

const props = defineProps<{ csrf: string; service: Service }>()
const emit = defineEmits<{ unauthorized: [] }>()
const pending = defineModel<boolean>('pending', { required: true })
const [name, unit] = services[props.service]
const base = 'services/' + props.service + '/'
const tabs = { sale: 'فروش و موجودی', price: 'قیمت‌گذاری و هزینه‌ها', connection: 'اتصال و کلیدها', history: 'سابقه تغییرات' }
const tab = ref<keyof typeof tabs>('sale')
const saved = ref<Snapshot>(), form = ref<Terms>(), fixed = ref(true), reason = ref('')
const key = ref(''), action = ref<'keep' | 'replace' | 'remove'>('keep')
const status = ref<Status>(), checked = ref(''), report = ref<Report>()
const history = ref<{ items: Change[]; more: boolean }>(), page = ref(1), retry = ref(0)
const error = ref(''), readError = ref(''), stale = ref(false), success = ref(false)
const modal = ref<InstanceType<typeof Confirmation>>()
const reviewed = ref<{ revision: string; value: Terms; confirmed: true; reason: string; api_key?: string }>()
const differences = computed(() => saved.value && reviewed.value ? changes(saved.value, reviewed.value.value, action.value) : [])

function reset(next: Snapshot) {
  saved.value = next
  form.value = draft(next.value)
  fixed.value = next.value.markup_toman !== '0'
  action.value = 'keep'
  key.value = reason.value = error.value = ''
  stale.value = success.value = false
  reviewed.value = undefined
}
async function load() {
  if (pending.value) return
  pending.value = true
  try {
    reset(await request<Snapshot>(base + 'settings'))
  } catch (e) {
    error.value = failureText(e)
    pending.value = false
    if (denied(e)) emit('unauthorized')
  } finally {
    pending.value = false
  }
}
onMounted(load)
watch([tab, saved, page, retry], async (_, __, cleanup) => {
  if (!saved.value) return
  const controller = new AbortController()
  const get = <T,>(path: string) => request<T>(base + path, undefined, undefined, controller.signal)
  cleanup(() => controller.abort())
  readError.value = ''
  status.value = report.value = history.value = undefined
  try {
    if (tab.value === 'sale') report.value = await get<Report>('orders')
    else if (tab.value === 'history') history.value = await get<{ items: Change[]; more: boolean }>('history?page=' + page.value)
    else if (tab.value === 'connection') {
      status.value = await get<Status>('status')
      checked.value = stamp(new Date().toISOString())
      if (status.value.revision !== saved.value.revision) {
        stale.value = true
        error.value = 'نسخه عوض شده. آخرین تنظیمات رو بگیرین و دوباره بررسی کنین.'
      }
    }
  } catch (e) {
    if (controller.signal.aborted) return
    readError.value = failureText(e)
    if (denied(e)) emit('unauthorized')
  }
})
function review() {
  if (!saved.value || !form.value || pending.value || stale.value) return
  success.value = false
  const { value, error: issue } = validate(props.service, form.value, fixed.value)
  if (!value) {
    error.value = issue ?? ''
    tab.value = error.value.includes('خرید') ? 'sale' : error.value.includes('پاسخ') ? 'connection' : 'price'
    return
  }
  if (action.value === 'replace' && !/^trial_[0-9a-f]{32}$/.test(key.value)) {
    tab.value = 'connection'
    error.value = 'کلید ساختگی درست نیست. قالب زیر کادر رو بررسی کنین.'
    return
  }
  if (!changes(saved.value, value, action.value).length) {
    error.value = 'هنوز چیزی عوض نشده.'
    return
  }
  if (!validReason(reason.value) || /trial_/i.test(reason.value)) {
    error.value = 'دلیل تغییر رو بدون کلید و اطلاعات شخصی، توی ۱ تا ۱۶۰ حرف بنویسین.'
    return
  }
  error.value = ''
  reviewed.value = { revision: saved.value.revision, value, confirmed: true, reason: reason.value.trim(),
    ...(action.value === 'keep' ? {} : { api_key: action.value === 'remove' ? '' : key.value }) }
  modal.value?.show()
}
async function save(body: object, signal: AbortSignal) {
  if (!reviewed.value || stale.value || pending.value) return
  pending.value = true
  try {
    reset(await request<Snapshot>(base + 'settings', body, props.csrf, signal))
    success.value = true
  } catch (e) {
    stale.value = !(e instanceof ApiError) || ![401, 403, 422, 429].includes(e.status)
    if (stale.value) {
      key.value = ''
      reviewed.value = undefined
      error.value = e instanceof ApiError && e.status === 409 ? failureText(e)
        : 'نتیجه ذخیره مشخص نیست. اول آخرین نسخه رو بگیرین.'
    }
    throw e
  } finally {
    pending.value = false
  }
}
</script>

<template>
  <div class="flex flex-wrap gap-2 mb-4" role="group" aria-label="تنظیمات خدمت">
    <button v-for="(title,id) in tabs" :key="id" class="btn" :class="{ white: tab !== id }"
      :aria-current="id === tab ? 'page' : undefined" :disabled="pending" @click="tab = id">{{ title }}</button>
  </div>
  <p v-if="readError" class="warning mb-4" role="alert">{{ readError }}
    <button class="underline" @click="retry++">تلاش دوباره</button></p>
  <template v-if="!form || !saved">
    <p v-if="error" role="alert" class="warning">{{ error }} <button :disabled="pending" @click="load">تلاش دوباره</button></p>
    <p v-else role="status">داریم تنظیمات رو می‌گیریم…</p>
  </template>
  <section v-else-if="tab === 'history'" class="panel">
    <h2>سابقه تغییرات {{ name }}</h2>
    <p class="hint">زمان‌ها به وقت تهرانه. روی هر نسخه بزنین تا مقدارهای ذخیره‌شده رو ببینین.</p>
    <p v-if="!history && !readError" role="status">داریم سابقه رو می‌گیریم…</p>
    <template v-if="history">
      <p v-if="!history.items.length" class="mt-4">تغییری ثبت نشده.</p>
      <details v-for="entry in history.items" :key="entry.revision" class="py-4 border-b border-line">
        <summary class="cursor-pointer">نسخه {{ number(entry.revision) }} · {{ stamp(entry.at) }} · مالک {{ entry.by_self ? '(شما)' : '' }} · {{ entry.reason }}</summary>
        <div class="mt-3 bg-pale px-4 rounded-xl">
          <div v-for="(value,label) in fields(entry.value)" :key="label" class="detail flex-wrap"><span>{{ label }}</span><bdi>{{ value }}</bdi></div>
          <div class="detail"><span>کلید اتصال</span>{{ entry.has_key ? 'ذخیره شده' : 'بدون کلید' }}</div>
        </div>
      </details>
      <div v-if="page > 1 || history.more" class="actions">
        <button class="btn white" :disabled="page === 1" @click="page--">قبلی</button>
        <button class="btn white" :disabled="!history.more" @click="page++">بعدی</button>
      </div>
    </template>
  </section>
  <template v-else>
    <div v-if="tab === 'sale'" class="stats">
      <div class="panel"><div><small>فروش واقعی</small><strong>غیرفعال</strong></div></div>
      <div class="panel"><div><small>رزرو و تحویل قبلی</small><strong>{{ report ? number(report.committed) : '—' }}</strong> {{ unit }}</div></div>
      <div class="panel"><div><small>ظرفیت باقی‌مونده</small><strong>{{ report ? number(report.available) : '—' }}</strong> {{ unit }}</div></div>
    </div>
    <form class="panel" autocomplete="off" @submit.prevent="review" @input="success = false; if (!stale) error = ''">
      <div class="split mb-4 flex-wrap">
        <h2>تنظیمات آزمایشی {{ name }}</h2><span class="pill neutral">نسخه {{ number(saved.revision) }}</span>
      </div>
      <fieldset :disabled="pending || stale">
        <template v-if="tab === 'sale'">
          <p class="warning mb-5">فقط مالک می‌تونه خرید آزمایشی انجام بده. اگه فروش رو ببندین، پیگیری سفارش‌های قبلی ادامه داره.</p>
          <div class="grid sm:grid-cols-2 gap-4">
            <label>فروش آزمایشی<select v-model="form.enabled" class="field">
              <option :value="false">خاموش</option><option :value="true">روشن</option>
            </select></label>
            <label v-for="(label,k) in access" :key="k">{{ label }} ({{ unit }})
              <input class="field" dir="ltr" v-model="form[k]" inputmode="numeric" maxlength="19" :readonly="service === 'gift' && k !== 'stock'">
            </label>
          </div>
          <p class="hint mt-3">رزرو و تحویل هر دو مسیر از موجودی کل کم می‌شه.
            <template v-if="service === 'premium'">فقط دوره‌های ۳، ۶ و ۱۲ ماهه داخل بازه رو نشون می‌دیم.</template>
            <template v-if="service === 'gift'">هر بار فقط یک هدیه می‌شه سفارش داد.</template>
            <a :href="'/admin/#services/' + service + '/orders'" target="_blank" rel="noopener" class="text-brand underline">دیدن سفارش‌ها</a>
          </p>
        </template>
        <template v-else-if="tab === 'price'">
          <div class="grid sm:grid-cols-2 gap-4">
            <label v-for="(label,k) in pricing" :key="k">{{ label }}
              <input class="field" dir="ltr" v-model="form[k]" inputmode="numeric" maxlength="19">
            </label>
            <label>روش سود<select v-model="fixed" class="field">
              <option :value="false">درصدی</option><option :value="true">مبلغ ثابت برای هر سفارش</option>
            </select></label>
            <label v-if="fixed">سود ثابت هر سفارش (تومان)<input v-model="form.markup_toman" dir="ltr" class="field" maxlength="19" inputmode="numeric"></label>
            <label v-else>سود درصدی (٪)<input v-model="form.markup_bps" dir="ltr" class="field" maxlength="22" inputmode="decimal"></label>
          </div>
          <details class="bg-pale p-4 rounded-xl mt-4">
            <summary class="cursor-pointer font-bold">قیمت و سود چطور حساب می‌شن؟</summary>
            <p class="mt-2">قیمت پایه هر {{ unit }} رو در تعداد ضرب می‌کنیم و سود انتخابی رو اضافه می‌کنیم. سود ثابت فقط یک بار حساب می‌شه. کارمزد با فروشگاهه. اگه از سقف بگذره یا سود خالص به حداقل نرسه، سفارش متوقف می‌شه.</p>
          </details>
        </template>
        <template v-else>
          <div class="grid sm:grid-cols-2 gap-4">
            <label>تامین‌کننده<select class="field" v-model="form.provider" @change="key = ''; action = 'keep'">
              <option v-for="(label,id) in providers" :key="id" :value="id">{{ label }}</option>
            </select></label>
            <label>مهلت پاسخ (ثانیه)<input class="field" dir="ltr" inputmode="numeric" maxlength="2" v-model="form.timeout_seconds"></label>
            <label>کلید اتصال<select v-model="action" class="field" @change="key = ''">
              <option value="keep">{{ form.provider !== saved.value.provider ? 'مسیر جدید بدون کلید' : 'بدون تغییر' }}</option>
              <option value="replace">جایگزینی با کلید ساختگی</option>
              <option v-if="saved.has_key && form.provider === saved.value.provider" value="remove">حذف از نسخه بعدی</option>
            </select></label>
            <label v-if="action === 'replace'">کلید ساختگی جدید
              <input class="field" type="password" v-model="key" autocomplete="new-password" dir="ltr" maxlength="38">
              <small class="hint">فقط <bdi>trial_</bdi> و بعدش ۳۲ نویسه از <bdi>0–9</bdi> و <bdi>a–f</bdi> بنویسین.</small>
            </label>
          </div>
          <p v-if="form.provider === 'trial-b'" class="hint mt-4">
            پاسخ اول قطع می‌شه و وضعیت همون سفارش رو پیگیری می‌کنیم.
            <template v-if="service === 'stars'">قرارداد ساماریتن با ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ استارز شبیه‌سازی می‌شه.</template>
            <template v-else-if="service === 'gift' || service === 'premium'">رسید نمونه با ساختار تراکنش ربات تلگرام بررسی می‌شه.</template>
            هیچ درخواستی به بیرون نمی‌فرستیم.
          </p>
          <p class="warning mt-4">کلید واقعی وارد نکنین. کلید قبلی به مسیر جدید منتقل نمی‌شه. پیگیری تحویل از مسیر اولیه ادامه داره.</p>
        </template>
        <label class="block mt-5">دلیل تغییر<input v-model="reason" class="field" maxlength="160" placeholder="چرا این تنظیمات رو عوض می‌کنین؟"></label>
        <p class="hint mt-2">همه بخش‌های این خدمت با هم ذخیره می‌شن. توی دلیل، کلید یا اطلاعات شخصی ننویسین.</p>
      </fieldset>
      <p class="warning mt-4" role="alert" v-if="error">{{ error }}</p>
      <p class="success mt-4" role="status" v-if="success">تغییرات ذخیره شد.</p>
      <div class="actions">
        <button v-if="stale" type="button" class="btn" :disabled="pending" @click="load">گرفتن نسخه تازه</button>
        <template v-else>
          <button type="submit" class="btn" :disabled="pending">مرور تغییرها</button>
          <button type="button" class="btn white" :disabled="pending" @click="reset(saved)">برگشت به نسخه ذخیره‌شده</button>
        </template>
      </div>
    </form>
    <Confirmation ref="modal" :title="'تغییرات ' + name + ' رو تایید می‌کنین؟'" :pending="pending"
      action="تایید تغییرها" :reason="reviewed?.reason ?? ''"
      :authorization="reviewed ? { csrf, path: base + 'settings', body: reviewed, submit: save } : undefined"
      @reload="load" @unauthorized="emit('unauthorized')">
      <div class="detail"><span>نسخه فعلی</span>{{ number(saved.revision) }}</div>
      <div v-for="item in differences" :key="item.label" class="detail flex-wrap">
        <span>{{ item.label }}</span><div><bdi>{{ item.before }}</bdi> ← <bdi class="font-bold">{{ item.after }}</bdi></div>
      </div>
    </Confirmation>
    <section v-if="tab === 'connection'" class="panel mt-4">
      <div class="split flex-wrap"><h2>وضعیت اتصال</h2>
        <button class="btn white" :disabled="pending || (!status && !readError)" @click="retry++">بررسی وضعیت</button></div>
      <template v-if="status">
        <div class="detail"><span>مسیر ذخیره‌شده</span>{{ providers[status.provider] }} · {{ status.mode === 'disabled' ? 'خاموش' : 'آزمایشی' }}</div>
        <div class="detail"><span>کلید ساختگی</span>{{ status.has_key ? 'ذخیره شده' : 'بدون کلید' }}</div>
        <div class="detail"><span>اتصال بیرونی</span>قطع</div>
        <p class="hint">آخرین بررسی پنل · {{ checked }} به وقت تهران</p>
      </template>
    </section>
  </template>
</template>
