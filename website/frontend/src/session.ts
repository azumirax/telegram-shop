import { computed, reactive, watch } from 'vue'
import { normalize, type Draft, type Product } from './catalog'

interface Challenge {
  account: string
  mobile: string
  issued: number
  code: string
  attempts: number
}
export type Stage = 'unpaid' | 'upload' | 'review' | 'fix' | 'rejected' |
  'paid' | 'fulfilling' | 'complete' | 'cancelled' | 'refunded'
export interface Order extends Draft {
  id: string
  stage: Stage
  created: number
  receipts: number
}
interface Customer {
  id: string
  first: string
  last: string
  mobile: string
  orders: Order[]
}
interface Session {
  draft: Draft | null
  selection?: { product: Product; amount: string; recipient: string; gift: boolean }
  checkout: boolean
  loggedIn: boolean
  active: string
  selected: string
  customers: Record<string, Customer>
  challenge: Challenge | null
  sent: Record<string, number[]>
  next: string
  salt: string
}

export const sampleMobile = '09•• ••• 1234'
const key = 'starino.demo.v1'
function restore(): Session {
  try {
    const saved = sessionStorage.getItem(key)
    if (saved) return JSON.parse(saved)
  } catch {
    // Some browsers block storage in locally opened files. Keep the demo in memory.
  }
  return {
    draft: null, checkout: false, loggedIn: false, active: '', selected: '',
    customers: {}, challenge: null, sent: {}, next: '',
    salt: crypto.getRandomValues(new Uint32Array(4)).join('-'),
  }
}

export const session = reactive<Session>(restore())
watch(session, state => {
  try {
    sessionStorage.setItem(key, JSON.stringify(state))
  } catch {
    // The preview still works until this tab is refreshed.
  }
})
export const customer = computed(() => session.customers[session.active])
export const currentOrder = computed(() => customer.value?.orders.find(item => item.id === session.selected))

export function cancelDraft() {
  session.selection = undefined
  session.draft = null
  session.checkout = false
}

export function signOut() {
  cancelDraft()
  session.loggedIn = false
  session.active = session.selected = session.next = ''
  session.challenge = null
  location.hash = '/'
}

export function mobileDigits(input: string) {
  return normalize(input).replace(/[\s-]/g, '').match(/^(?:0|(?:\+|00)?98)(9\d{9})$/)?.[1]
}

// Keep the full input out of storage. These local demo accounts confer no access.
export async function requestCode(digits?: string): Promise<string> {
  let account = 'sample'
  if (digits) {
    if (!crypto.subtle) return 'برای ادامه در این مرورگر از شماره نمونه استفاده کنید.'
    const data = new TextEncoder().encode(session.salt + digits)
    const digest = await crypto.subtle.digest('SHA-256', data)
    account = Array.from(new Uint8Array(digest)).join('-')
  }
  const mobile = digits ? '0' + digits.slice(0, 3) + ' ••• ' + digits.slice(-4) : sampleMobile
  return issue(account, mobile)
}

export function issue(account: string, mobile: string): string {
  const issued = Date.now()
  const sent = (session.sent[account] ?? []).filter(t => issued - t < 3600000)
  if (sent.length >= 5) return 'برای این شماره پنج کد درخواست شده است. یک ساعت دیگر دوباره تلاش کنید.'
  if (sent.some(t => issued - t < 60000)) return 'بین دو درخواست کد باید یک دقیقه فاصله باشد.'
  session.sent[account] = [...sent, issued]
  const code = String(crypto.getRandomValues(new Uint32Array(1))[0]! % 1000000).padStart(6, '0')
  session.challenge = { account, mobile, issued, code, attempts: 0 }
  return ''
}

export function verify(code: string): string {
  const challenge = session.challenge
  if (!challenge || Date.now() - challenge.issued >= 120000) return 'اعتبار کد تمام شده است. کد تازه بگیرید.'
  if (challenge.attempts >= 5) return 'پنج بار کد نادرست وارد شد. کد تازه بگیرید.'
  if (challenge.code !== normalize(code.trim())) {
    challenge.attempts++
    return challenge.attempts >= 5
      ? 'پنج بار کد نادرست وارد شد. کد تازه بگیرید.'
      : 'کد درست نیست. کد شش‌رقمی نمونه را وارد کنید.'
  }
  const { account, mobile } = challenge
  session.challenge = null
  session.active = account
  session.customers[account] ??= {
    mobile, first: '', last: '', orders: [],
    id: 'S-' + (1001 + Object.keys(session.customers).length),
  }
  return ''
}

export function enter() {
  if (!customer.value?.first) {
    location.replace('#/profile')
    return
  }
  session.loggedIn = true
  const page = session.checkout && session.draft ? 'summary' : session.next || 'account'
  location.replace('#/' + page)
  session.next = ''
}

export function placeOrder() {
  if (!session.loggedIn || !session.draft || !customer.value) return
  const orders = customer.value.orders
  session.selected = customer.value.id + '-' + String(orders.length + 1).padStart(3, '0')
  orders.unshift({
    ...session.draft, id: session.selected, stage: 'unpaid', created: Date.now(), receipts: 0,
  })
  cancelDraft()
  location.replace('#/payment')
}
