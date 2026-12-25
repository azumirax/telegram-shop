// این ورودی فقط برای فایل بازبینی و آزمایش متصل محلی است.
import { api, connected, loadCatalog } from './localApi'
import { initializeSession, session } from './session'
import type { Draft } from './catalog'

export { default as Checkout } from './components/Checkout.vue'
export { faq, infoTitles, infoPages, channelUrl, supportUrl } from './info'
export { choices, connected, limits, listed, lowest, problem } from './localApi'

export const copy = {
  footer: 'پیش‌نمایش خصوصی استارینو · سفارش، پرداخت و پیامک واقعی غیرفعال‌اند.',
  availability: 'قیمت‌ها نمونه‌اند. در این پیش‌نمایش سفارش و پرداخت واقعی انجام نمی‌شود.',
  prices: 'مبلغ‌ها به تومان و برای پیش‌نمایش هستند. امکان پرداخت واقعی وجود ندارد.',
  recipient: 'فقط قالب نام کاربری بررسی می‌شود. از نام کاربری آزمایشی استفاده کنید.',
  placeholder: '@sample_user',
  notice: 'قیمت نمونه است. این خرید آزمایشی است و پرداخت واقعی ندارد.',
  suggestion: { label: 'استفاده از نام کاربری نمونه', mine: 'sample_user', gift: 'sample_friend' },
}
export const accountPages = {
  login: 'ورود یا ثبت‌نام', otp: 'تأیید شماره', profile: 'تکمیل مشخصات', summary: 'خلاصه سفارش',
  payment: 'پرداخت آزمایشی', orders: 'سفارش‌های من', order: 'پیگیری سفارش', account: 'حساب کاربری',
}
export const path = (slug: string) => '#/' + slug
export function readPath() {
  const page = location.hash.replace(/^#\/?/, '')
  // Check history navigation before mounting a protected view, even on a fast Back after logout.
  if (!session.loggedIn && ['account', 'orders', 'order', 'summary', 'payment'].includes(page)) {
    session.next = page
    history.replaceState(null, '', path('login'))
    return 'login'
  }
  return page
}
export const phone = () => undefined
export const loggedIn = () => session.loggedIn
export const tracking = 'orders'
export function accountLink() {
  if (!session.loggedIn) {
    session.checkout = false
    session.next = ''
  }
}
export function setTitle(title: string) {
  document.title = title + ' | استارینو · پیش‌نمایش'
}
export async function initialize() {
  if (!connected) return
  if (location.pathname !== '/') {
    history.replaceState(null, '', '/'+(location.hash || '#'+location.pathname))
  }
  await Promise.all([loadCatalog(), initializeSession()])
}
export const savedSelection = () => [session.selection, session.draft]
export function saveSelection(item: NonNullable<typeof session.selection>) {
  session.selection = item
}
export const customPrice = (product: string, amount: number) => api<{price: number}>('prices',{product,amount})
export async function begin(selection: Omit<Draft, 'price'|'quotedAt'>, price: number) {
  session.draft = connected
    ? await api<NonNullable<typeof session.draft>>('quotes',selection)
    : { ...selection, price, quotedAt: Date.now() }
  session.selection = undefined
  session.checkout = true
  session.next = ''
  location.hash = session.loggedIn ? '/summary' : '/login'
}
