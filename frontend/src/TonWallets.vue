<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { request } from './api'
import { stamp } from './business'
import { coins, denied, failureText } from './ton'
import { mayChange, roles, states, type Invoices, type Role, type Wallets } from './tonWallets'
import WalletChange from './WalletChange.vue'
import WalletText from './WalletText.vue'

defineProps<{ csrf: string }>()
const emit = defineEmits<{ unauthorized: []; close: [] }>()
const pending = defineModel<boolean>('pending', { required: true })
const tabs = { ...roles, previous: 'آدرس‌های قبلی' }
const tab = ref<keyof typeof tabs>('receive'), editing = ref<Role>()
const data = ref<Wallets>(), invoices = ref<{ id: string; page: number; result: Invoices }>()
const current = computed(() => tab.value === 'previous' ? null : data.value?.[tab.value])
const message = ref(''), error = ref('')

function show(next: keyof typeof tabs) {
  tab.value = next
  editing.value = invoices.value = undefined
  error.value = message.value = ''
}
async function load(id?: string, page = 1) {
  if (pending.value) return
  show(tab.value)
  pending.value = true
  try {
    if (id) {
      const result = await request<Invoices>('ton/wallets/' + encodeURIComponent(id) + '/invoices?page=' + page)
      invoices.value = { id, page, result }
    } else {
      data.value = undefined
      data.value = await request<Wallets>('ton/wallets')
    }
  } catch (e) {
    error.value = failureText(e)
    if (denied(e)) {
      pending.value = false
      emit('unauthorized')
    }
  } finally {
    pending.value = false
  }
}
function saved(result: Wallets) {
  data.value = result
  show(tab.value)
  message.value = 'کیف ثبت شد. این تغییر فقط برای درخواست‌های تازه‌ست.'
}
onMounted(() => load())
</script>

<template>
  <section class="panel">
    <div class="split flex-wrap">
      <h2>کیف‌های TON</h2>
      <span v-if="data" class="pill">{{ data.network === 'testnet' ? 'شبکه آزمایشی' : 'شبکه اصلی · فقط نمایش' }}</span>
      <button class="btn white" :disabled="pending" @click="emit('close')">بازگشت به اتصال سرویس‌ها</button>
    </div>
    <p class="warning my-3">کلید خصوصی یا عبارت بازیابی رو اینجا وارد نکنین. برای بررسی کیف، پول نفرستین.</p>
    <p v-if="error" role="alert" class="warning mb-3">{{ error }}</p>
    <p v-if="message" role="status" class="success mb-3">{{ message }}</p>
    <template v-if="data">
      <div class="subnav" role="group" aria-label="کیف‌های TON">
        <button v-for="(name, key) in tabs" :key="key" :disabled="pending"
          :aria-current="!editing && tab === key ? 'page' : undefined" @click="show(key)">{{ name }}</button>
        <button v-if="editing" aria-current="page" disabled>مرور تغییر</button>
      </div>
      <WalletChange v-if="editing" :role="editing" :data="data" :csrf="csrf" v-model:pending="pending"
        @unauthorized="emit('unauthorized')" @cancel="show(tab)" @saved="saved" @refresh="load()" />
      <template v-else-if="tab !== 'previous'">
        <div class="split flex-wrap">
          <h3>کیف {{ roles[tab] }} <span v-if="current">· نسخه {{ current.version }}</span></h3>
          <span class="pill neutral">{{ tab === 'receive' ? 'فقط دریافت' : 'ارسال خودکار خاموشه' }}</span>
        </div>
        <WalletText v-if="current" :value="current.address" label="آدرس عمومی" />
        <p v-else class="mt-3">آدرس عمومی این کیف توی پنل ثبت نشده.</p>
        <p v-if="data.network === 'testnet' && !data.receive" class="warning mt-3">
          اول آدرس دریافت آزمایشی رو توی تنظیمات خصوصی سرور بررسی کنین.
        </p>
        <div class="detail"><span>نوع کیف</span><bdi>V5R1</bdi></div>
        <div v-if="current" class="detail flex-wrap">
          <span>آخرین بررسی به وقت تهران</span><b>{{ current.checked_at ? stamp(current.checked_at) : 'ثبت نشده' }}</b>
        </div>
        <template v-if="tab === 'receive'">
          <div v-if="current" class="detail"><span>فاکتور باز</span><b>{{ current.open }}</b></div>
          <p v-if="current?.error" class="warning mb-3">وضعیت زنده واریزها رو نداریم. اتصال بازخوان رو بررسی کنین.</p>
          <p>آدرس تازه فقط برای فاکتورهای بعدیه. آدرس فاکتورهای قبلی عوض نمی‌شه.</p>
        </template>
        <template v-else>
          <div class="detail"><span>امضاکننده جدا</span><b>{{ data.signer_ready ? 'مالکیت تایید شده' : 'برای ارسال وصل نیست' }}</b></div>
          <div class="detail"><span>مقدار رزرو شده</span><bdi dir="ltr">{{ coins(data.reserved) }}</bdi></div>
          <div class="detail"><span>ارسال با نتیجه نامشخص</span><b>{{ data.unknown }}</b></div>
          <p v-if="data.network === 'testnet' && data.receive && !mayChange(data, tab)" class="warning">
            اول فروش رو متوقف کنین و رزروها و انتقال‌ها رو
            <a href="/admin/#ton" class="underline" target="_blank" rel="noopener">توی سفارش‌های TON</a>
            بررسی کنین. تا نتیجه مشخص نشده دوباره نفرستین.
          </p>
        </template>
        <div class="actions">
          <button v-if="data.network === 'testnet'" class="btn" :disabled="pending || !mayChange(data, tab)"
            @click="editing = tab; message = ''">{{ tab === 'receive' ? 'بررسی آدرس تازه' : 'بررسی کیف فروش' }}</button>
          <button class="btn white" :disabled="pending" @click="load()">دریافت آخرین وضعیت</button>
        </div>
      </template>
      <template v-else>
        <p v-if="!data.previous.length">آدرس قبلی ندارین.</p>
        <article v-for="wallet in data.previous" :key="wallet.id" class="pb-5 mb-4 border-b border-line">
          <h3>کیف {{ roles[wallet.role] }} · نسخه {{ wallet.version }}</h3>
          <WalletText label="آدرس قبلی" :value="wallet.address" />
          <template v-if="wallet.role === 'receive'">
            <div class="detail"><span>فاکتور باز</span><b>{{ wallet.open }}</b></div>
            <div class="detail"><span>واریز دیرهنگام</span><b>{{ wallet.late }}</b></div>
            <div class="detail flex-wrap"><span>آخرین بررسی به وقت تهران</span><b>{{ wallet.checked_at ? stamp(wallet.checked_at) : 'ثبت نشده' }}</b></div>
            <div class="detail flex-wrap"><span>آخرین موقعیت خوانده شده</span><bdi>{{ wallet.cursor || 'هنوز نخوندیم' }}</bdi></div>
            <p v-if="wallet.error" class="warning">وضعیت زنده این آدرس رو نداریم. اتصال بازخوان رو بررسی کنین.</p>
            <p class="my-3">این آدرس فقط برای پیگیری واریزهای قبلیه. فاکتور تازه برای این آدرس نمی‌سازیم.</p>
            <template v-if="invoices?.id === wallet.id">
              <p v-if="!invoices.result.items.length">فاکتوری برای این آدرس نداریم.</p>
              <div v-for="item in invoices.result.items" :key="item.id" class="mb-3 p-3 bg-pale rounded-xl">
                <div class="split flex-wrap"><b>{{ states[item.state] }}</b><bdi dir="ltr">{{ coins(item.nano) }}</bdi></div>
                <code class="select-all" dir="ltr">{{ item.id }}</code>
                <p class="hint">پایان مهلت · {{ stamp(item.expires_at) }} به وقت تهران</p>
              </div>
              <div class="actions">
                <button v-if="invoices.page > 1" class="btn white" :disabled="pending" @click="load(wallet.id, invoices.page - 1)">قبلی</button>
                <button v-if="invoices.result.more" class="btn white" :disabled="pending" @click="load(wallet.id, invoices.page + 1)">بعدی</button>
                <button class="btn white" :disabled="pending" @click="invoices = undefined">بستن فاکتورها</button>
              </div>
            </template>
            <button v-else class="btn white" :disabled="pending" @click="load(wallet.id)">دیدن فاکتورها</button>
          </template>
        </article>
        <h3 class="mt-5">سابقه تغییر کیف‌ها</h3>
        <p v-if="!data.history.length">هنوز تغییری ثبت نشده.</p>
        <details v-for="entry in data.history" :key="entry.revision" class="py-3 border-b border-line">
          <summary class="cursor-pointer">کیف {{ roles[entry.role] }} · {{ stamp(entry.at) }} به وقت تهران</summary>
          <p class="mt-3">نسخه {{ entry.revision }} · {{ entry.reason }}</p>
          <WalletText v-if="entry.previous" label="آدرس قبلی" :value="entry.previous" />
          <WalletText label="آدرس ثبت شده" :value="entry.address" />
        </details>
      </template>
    </template>
    <button v-else-if="error" class="btn" :disabled="pending" @click="load()">تلاش دوباره</button>
    <p v-if="pending" role="status" class="mt-3">داریم درخواست رو بررسی می‌کنیم…</p>
  </section>
</template>
