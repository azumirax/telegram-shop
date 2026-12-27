<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronLeft, CircleCheck, Eye, History, Info, LockKeyhole, Palette, ReceiptText, Wallet, Settings2, ShieldCheck, X } from '@lucide/vue'
import ReasonField from './ReasonField.vue'
import { digits, permissions, toggleGrant, validReason, type Change, type Grant, type Session } from './model'

const props = defineProps<{ state: Session; saved: boolean; pending: boolean }>()
const emit = defineEmits<{ save: [Change]; history: [] }>()
const descriptions = {
  'appearance.manage': { title: 'مدیریت ظاهر و منوها', hint: 'ویرایش پیام‌ها و دکمه‌ها در تلگرام', icon: Palette },
  'settings.view': { title: 'مشاهده تنظیمات', hint: 'دیدن تنظیمات فروشگاه در پنل وب', icon: Eye },
  'settings.edit': { title: 'ویرایش تنظیمات', hint: 'تغییر و بازنشانی تنظیمات فروشگاه', icon: Settings2 },
  'receipt.review': { title: 'بررسی رسید', hint: 'مشاهده و بررسی رسید و ثبت مغایرت', icon: ReceiptText },
  'wallet.credit': { title: 'شارژ دستی', hint: 'افزایش اعتبار یک کاربر با شناسه بانکی', icon: Wallet },
  'identity.review': { title: 'بررسی احراز کامل', hint: 'مشاهده مدارک و ثبت نتیجه بررسی هویت', icon: ShieldCheck },
  'history.view': { title: 'مشاهده تاریخچه', hint: 'دیدن تغییرات ثبت‌شده در وب و تلگرام', icon: History },
}
const manager = props.state.manager
const original = manager?.grants ?? []
const selected = ref<Grant[]>([...original])
const reason = ref('')
const modal = ref<HTMLDialogElement>()
const changes = computed(() => permissions.filter(p => original.includes(p) !== selected.value.includes(p)))
const ready = computed(() => changes.value.length && validReason(reason.value) && !props.pending)
function cancel() {
  selected.value = [...original]
  reason.value = ''
}
function confirm() {
  if (!ready.value || !modal.value?.open) return
  modal.value.close()
  emit('save', { grants: selected.value, reason: reason.value.trim() })
}
</script>

<template>
  <details class="panel mb-4">
    <summary class="cursor-pointer font-bold">دسترسی‌های TON</summary>
    <p class="mt-3">فقط مالک گزارش سفارش و واریز، مغایرت‌ها و وضعیت اتصال رو می‌بینه.</p>
    <p>برای تغییر فاصله دریافت نرخ، به مدیر دسترسی مشاهده و ویرایش تنظیمات بدین. بقیه تنظیمات TON دست مالکه.</p>
    <p>برای دیدن سابقه TON، مشاهده تنظیمات و تاریخچه لازمه. متن و ظاهر ربات رو از تلگرام عوض کنین.</p>
  </details>
  <div class="access-grid">
    <section class="panel members">
      <h2 class="mb-4">اعضای فروشگاه</h2>
      <div class="person split">
        <div class="flex items-center gap-3">
          <div class="avatar">{{ state.name[0] }}</div>
          <div><h3>{{ state.name }}</h3><span class="hint">مالک</span></div>
        </div>
        <LockKeyhole />
      </div>
      <div v-if="manager" class="person split bg-pale border border-[#85b9ab]">
        <div class="flex items-center gap-3">
          <div class="avatar manager">{{ manager.name[0] }}</div>
          <div><h3>{{ manager.name }}</h3><span class="hint">مدیر</span></div>
        </div>
        <ChevronLeft />
      </div>
      <div class="mt-5 pt-5 border-t border-line">
        <h3 class="flex items-center gap-2 text-brand"><ShieldCheck /> اختیار مالک</h3>
        <p class="mt-2 text-sm">فقط مالک می‌تواند مجوزهای مدیر را تغییر دهد. دسترسی کامل مالک همیشه برقرار است.</p>
      </div>
    </section>
    <form v-if="manager" class="panel rights" @submit.prevent="ready && modal?.showModal()">
      <div class="split border-b border-line pb-3">
        <h2 class="flex items-center gap-2"><span class="avatar manager">{{ manager.name[0] }}</span>
          مجوزهای {{ manager.name }}
        </h2>
        <span class="pill">{{ digits(selected.length) }} مجوز فعال</span>
      </div>
      <button v-for="code in permissions" :key="code" type="button" role="switch" :aria-checked="selected.includes(code)"
        :aria-label="descriptions[code].title" :disabled="pending" class="split option"
        @click="selected = toggleGrant(selected, code)">
        <span class="flex items-center gap-3">
          <span class="icon"><component :is="descriptions[code].icon" /></span>
          <span><b class="block">{{ descriptions[code].title }}</b>
            <span class="hint">{{ descriptions[code].hint }}</span>
          </span>
        </span>
        <span class="switch"></span>
      </button>
      <template v-if="saved && !changes.length">
        <div class="success mt-4" role="status"><CircleCheck />
          <div><b>دسترسی {{ manager.name }} به‌روز شد.</b><small class="block">تغییر در تاریخچه ثبت شد.</small></div>
        </div>
        <button type="button" class="btn white mt-4 w-full" @click="emit('history')"><History />مشاهده تاریخچه</button>
      </template>
      <template v-else>
        <ReasonField v-model="reason" />
        <div class="actions">
          <button class="btn" :disabled="!ready">{{ pending ? 'در حال بررسی…' : 'بررسی تغییرات' }}</button>
          <button type="button" class="btn white" :disabled="pending" @click="cancel">انصراف</button>
        </div>
      </template>
      <dialog ref="modal" class="panel" aria-labelledby="grant-title">
        <div class="split">
          <span class="icon peach"><ShieldCheck /></span>
          <button type="button" aria-label="بستن" class="p-2" @click="modal?.close()"><X /></button>
        </div>
        <h2 id="grant-title" class="my-4">دسترسی {{ manager.name }} تغییر کند؟</h2>
        <p v-if="selected.includes('settings.view') && !selected.includes('settings.edit')">
          {{ manager.name }} می‌تواند تنظیمات فروشگاه را ببیند، اما اجازه ویرایش آن‌ها را ندارد.
        </p>
        <div class="rounded-xl border border-line p-4 my-4 bg-[#f8faf9]">
          <div v-for="code in changes" :key="code" class="split flex-wrap mb-3">
            <b>{{ descriptions[code].title }}</b>
            <div class="flex items-center gap-2">
              <span class="pill neutral">{{ original.includes(code) ? 'فعال' : 'غیرفعال' }}</span>
              ← <span class="pill">{{ selected.includes(code) ? 'فعال' : 'غیرفعال' }}</span>
            </div>
          </div>
          <div class="pt-3 border-t border-line">
            <div class="hint">دلیل تغییر</div>{{ reason.trim() }}
          </div>
        </div>
        <p class="flex items-center gap-2 text-[13px]"><Info /> این تغییر بلافاصله پس از تأیید اعمال می‌شود.</p>
        <div class="actions pt-4 border-t border-line">
          <button type="button" class="btn grow" :disabled="!ready" @click="confirm">تأیید تغییر دسترسی</button>
          <button type="button" class="btn white" @click="modal?.close()">انصراف</button>
        </div>
      </dialog>
    </form>
    <p v-else class="panel">حساب مدیر هنوز تعریف نشده است.</p>
  </div>
</template>

<style scoped>
.access-grid { display: grid; grid-template-columns: min(300px,32%) minmax(0,1fr); gap: 22px; align-items: start; }
.person { padding: 12px; margin-bottom: 7px; border-radius: 12px; }
.person svg { color: var(--color-muted); }
.rights .avatar { display: none; }
.option { width: 100%; min-height: 76px; border-bottom: 1px solid var(--color-line); text-align: right; }
.option:hover { background: #f9fbfa; }
.switch { flex-shrink: 0; display: flex; width: 42px; height: 25px; padding: 3px; border-radius: 20px; background: #a7bcb6; }
.switch::after { content: ''; width: 19px; height: 19px; border-radius: 50%; background: white; }
[aria-checked=true] .switch { background: #09766b; justify-content: flex-end; }
dialog { width: min(484px, 100vw - 32px); color: inherit; }
dialog::backdrop { background: #0b2e2b70; backdrop-filter: blur(2px); }
@media(max-width: 760px) {
  .members { display: none; }
  .access-grid { display: block; }
  .rights .avatar { display: grid; width: 36px; height: 36px; }
  .option { min-height: 67px; }
}
@media(max-width: 360px) { .option .icon {display: none;} }
</style>
