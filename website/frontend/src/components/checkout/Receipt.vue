<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import { Check, Copy, CreditCard, FileImage, ImagePlus, LockKeyhole, X } from '@lucide/vue'
import { fa } from '../../catalog'
import { api, connected, problem } from '../../localApi'
import { fromServer, type Order } from '../../session'

const props = defineProps<{ order: Order }>()
const copied = ref('')
const error = ref('')
const receipt = ref('')
const checking = ref(false)
const input = ref<HTMLInputElement>()
let preview = ''
let fileData: Blob | undefined
let clearNotice: ReturnType<typeof setTimeout>

async function copyAmount() {
  try {
    await navigator.clipboard.writeText(String(props.order.price))
    copied.value = 'مبلغ به تومان کپی شد.'
  } catch {
    copied.value = 'کپی خودکار در این مرورگر در دسترس نیست. مبلغ را انتخاب و کپی کنید.'
  }
  clearTimeout(clearNotice)
  clearNotice = setTimeout(() => { copied.value = '' }, 4200)
}

function clear() {
  if (input.value) input.value.value = ''
  if (preview) URL.revokeObjectURL(preview)
  fileData = undefined
  preview = receipt.value = error.value = ''
}
onUnmounted(() => { clear(); clearTimeout(clearNotice) })

async function begin() {
  if (props.order.stage !== 'unpaid') return
  if (connected) await api('orders/' + props.order.id + '/upload',{})
  props.order.stage = 'upload'
}
async function sample() {
  clear()
  if (connected) {
    checking.value = true
    try {
      await begin()
      const canvas = document.createElement('canvas')
      canvas.width = 520
      canvas.height = 160
      const ctx = canvas.getContext('2d')!
      ctx.fillStyle = '#fff'
      ctx.fillRect(0,0,520,160)
      ctx.fillStyle = '#1b1b38'
      ctx.font = '22px sans-serif'
      ctx.fillText('DEMO ' + props.order.id,20,45)
      ctx.fillText(String(props.order.price) + ' / ' + String(props.order.receipts+1),20,105)
      fileData = await new Promise<Blob>((resolve,reject) => canvas.toBlob(b => b ? resolve(b) : reject()))
    } catch (e) { error.value = problem(e); return }
    finally { checking.value = false }
  }
  receipt.value = 'sample'
  if (props.order.stage === 'unpaid') props.order.stage = 'upload'
}

async function choose() {
  const file = input.value?.files?.[0]
  if (!file) return
  clear()
  if (file.size > 5 * 1024 * 1024 || !['image/jpeg', 'image/png'].includes(file.type)) {
    error.value = 'تصویر JPG یا PNG تا ۵ مگابایت انتخاب کنید.'
    return
  }
  checking.value = true
  try {
    const bytes = new Uint8Array(await file.slice(0, 4).arrayBuffer())
    const prefix = bytes.join(',')
    if (!prefix.startsWith('255,216,255,') && prefix !== '137,80,78,71') {
      error.value = 'فایل تصویر معتبر نیست. نمونه دیگری را امتحان کنید.'
      return
    }
    const image = new Image()
    image.src = preview = URL.createObjectURL(file)
    await image.decode()
    await begin()
    fileData = file
    receipt.value = preview
  } catch {
    clear()
    error.value = 'تصویر باز نشد. تصویر دیگری انتخاب کنید.'
  } finally {
    checking.value = false
  }
}

async function submit() {
  if (checking.value || !receipt.value || !['upload', 'fix'].includes(props.order.stage)) return
  if (connected) {
    if (!fileData) return
    checking.value = true
    try {
      const updated = await api<Order>('orders/' + props.order.id + '/receipt',fileData)
      Object.assign(props.order,{reason:undefined},fromServer(updated))
    } catch (e) { error.value = problem(e); return }
    finally { checking.value = false }
  } else {
    props.order.stage = 'review'
    props.order.receipts++
  }
  clear()
  location.replace('#/order')
}
</script>

<template>
  <div class="co-card payment">
    <h1>{{ order.stage === 'fix' ? 'اصلاح رسید' : 'پرداخت و ارسال رسید' }}</h1>
    <p>کد پیگیری <bdi dir="ltr">{{ order.id }}</bdi></p>
    <p class="co-note"><LockKeyhole :size="18" /> پرداخت غیرفعال است. پول واریز نکنید و فقط از تصویر آزمایشی استفاده کنید.</p>
    <div class="amount">
      <span>مبلغ سفارش</span>
      <strong>{{ fa(order.price) }} تومان</strong>
      <button type="button" class="co-link" aria-label="کپی مبلغ" @click="copyAmount">
        <Copy :size="16" /> کپی
      </button>
    </div>
    <p v-if="copied" role="status">{{ copied }}</p>
    <section class="bank">
      <div><CreditCard :size="21" /> کارت مقصد <small>نمونه</small></div>
      <div class="number" dir="ltr" aria-label="شماره کارت پوشیده">•••• •••• •••• ••••</div>
      <div>صاحب کارت <bdi>•••• ••••</bdi>
        <button disabled type="button"><Copy :size="15" /> کپی شماره</button>
      </div>
    </section>
    <p v-if="order.stage === 'fix'" class="co-error">{{ order.reason || 'رسید خوانا نیست. تصویر واضح‌تری انتخاب کنید. نیازی به واریز دوباره نیست.' }}</p>
    <p v-else>در خرید کارت‌به‌کارت، مبلغ و مقصد را با سفارش تطبیق می‌دهید و تصویر رسید را همین‌جا می‌فرستید.</p>
    <h2>رسید پرداخت</h2>
    <div class="upload">
      <template v-if="!receipt">
        <button class="co-link" :disabled="checking" type="button" @click="input?.click()">
          <ImagePlus :size="21" /> {{ checking ? 'در حال بررسی تصویر…' : 'انتخاب تصویر آزمایشی' }}
        </button>
        <small>JPG یا PNG تا ۵ مگابایت</small>
        <button class="btn secondary" :disabled="checking" type="button" @click="sample">استفاده از رسید نمونه</button>
      </template>
      <template v-else>
        <div v-if="receipt === 'sample'" class="mock"><FileImage /> رسید نمونه <strong>{{ fa(order.price) }} تومان</strong></div>
        <img v-else :src="receipt" alt="تصویر آزمایشی انتخاب‌شده" />
        <button type="button" class="co-link" :disabled="checking" @click="clear"><X :size="16" /> حذف و انتخاب دوباره</button>
      </template>
      <input ref="input" hidden type="file" accept="image/png,image/jpeg" aria-label="تصویر رسید" @change="choose" />
    </div>
    <p v-if="error" class="co-error" role="alert">{{ error }}</p>
    <p v-if="connected" class="privacy">تصویر آزمایشی در پایگاه خصوصی این نمونه ذخیره می‌شود.</p>
    <p v-else class="privacy">تصویر فقط در همین صفحه دیده می‌شود و جایی فرستاده نمی‌شود.</p>
    <button class="btn submit" :disabled="checking || !receipt" type="button" @click="submit">
      ثبت رسید آزمایشی <Check :size="18" />
    </button>
    <a href="#/order" class="co-link">جزئیات سفارش و ادامه در فرصتی دیگر</a>
  </div>
</template>

<style scoped>
.payment { max-width: 560px; margin: auto; text-align: center }
.payment h2 { margin: 24px 0 12px; font-size: 18px; text-align: right }
.amount, .bank>div { display: flex; gap: 10px; align-items: center; flex-wrap: wrap }
.amount { margin: 18px 0 10px; font-size: 14px }
.amount strong { margin-right: auto; font-size: 18px; user-select: all }
.bank {
  background: linear-gradient(125deg, #393075, #5644bf); color: white;
  text-align: right; padding: 18px 22px; margin-bottom: 18px; border-radius: 18px; font-size: 14px;
}
.bank small, .bank button { margin-right: auto; background: #ffffff1c; padding: 4px 10px; border-radius: 8px }
.bank button { display: flex; align-items: center; gap: 6px; border: none; color: white; font-size: 13px }
.bank .number { font: bold clamp(18px, 5.5vw, 26px) monospace; justify-content: center; margin: 18px 0; letter-spacing: .04em }
.upload { padding: 14px; border: 1.5px dashed #c7c3df; border-radius: 16px; background: #fafaff }
.upload img { display: block; object-fit: contain; max-width: 100%; max-height: 156px; margin: 0 auto }
.upload small { display: block; color: var(--muted); margin: 0 0 12px }
.mock { display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: center; width: 100%; font-size: 14px }
.payment .privacy { margin: 12px 0; font-size: 13px }
.payment .submit { width: 100%; margin-bottom: 8px }
@media (max-width: 440px) {
  .bank { padding: 14px }
  .bank>div { gap: 6px }
  .bank button { padding: 4px 6px; font-size: 12px }
  .amount span { flex-basis: 100%; text-align: right }
  .amount strong { margin-right: 0 }
}
</style>
