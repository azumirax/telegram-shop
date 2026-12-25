// Public entry point. Only anonymous product data can cross the network.
import { applyDisplay, display, type Display } from './display'
import { infoPages, infoTitles, faq } from './articles'
import { packages, periods, type Draft, type Product } from './catalog'
export { default as Checkout } from './components/PublicLogin.vue'
export { faq, infoTitles, infoPages } from './articles'

const availability = 'فعلاً ورود و ثبت سفارش فعال نیست. می‌توانید محصولات و قیمت‌ها را بررسی کنید.'
export const copy = {
  get footer() { return display.brand + ' · فروشگاه مستقل خدمات تلگرام' },
  availability,
  prices: 'مبلغ‌ها به تومان هستند. در حال حاضر ثبت سفارش و پرداخت فعال نیست.',
  recipient: 'فقط قالب نام کاربری بررسی می‌شود. آن را با شناسه حساب تلگرام گیرنده تطبیق دهید.',
  placeholder: '@username',
  notice: 'فعلاً ثبت سفارش و پرداخت فعال نیست.',
  suggestion: null,
}
export const accountPages = { login: 'ورود یا ثبت‌نام' }
export const path = (slug: string) => '/' + slug
export const readPath = () => location.pathname.slice(1).replace(/\/$/, '')
export const loggedIn = () => false
export const tracking = 'login'
export const connected = true
export const phone = () => catalog.phone ?? undefined
export function setTitle() { /* Each page has a canonical, server-rendered title. */ }

type Catalog = Record<Product, Record<number, number>> & {
  minimum: number; maximum: number; phone?: string | null
  display?: Partial<Display>
  pages?: Record<string, {article: typeof infoPages[string]}>
}
let catalog: Catalog = { stars: {}, premium: {}, minimum: 50, maximum: 10000000 }

async function request(route: 'catalog' | 'prices', selection?: {product: Product; amount: number}) {
  const response = await fetch('/api/' + route, {
    method: selection ? 'POST' : 'GET',
    headers: { 'X-Starino': '1', 'Content-Type': 'application/json' },
    body: selection && JSON.stringify(selection),
    cache: 'no-store', credentials: 'same-origin', redirect: 'error',
    signal: AbortSignal.timeout(6500),
  })
  if (!response.ok) throw Error()
  return response.json()
}

export async function initialize() {
  if (readPath() === 'login') return
  try {
    const data: Catalog = await request('catalog')
    if (!data.stars || !data.premium) return
    catalog = data
    applyDisplay(data.display)
    for (const [slug, entry] of Object.entries(data.pages ?? {})) {
      if (!Object.hasOwn(infoPages, slug)) continue
      Object.assign(infoPages[slug], entry.article)
      infoTitles[slug] = entry.article.title
      if (slug === 'faq') faq.splice(0, faq.length, ...entry.article.sections)
    }
  } catch { /* Public articles remain readable when prices cannot be refreshed. */ }
}
export function problem() {
  return 'قیمت فعلاً در دسترس نیست. کمی بعد دوباره بررسی کنید.'
}
export function choices(product: Product) {
  const amounts = Object.keys(catalog[product]).map(Number)
  return amounts.length ? amounts : product === 'stars' ? packages : periods
}
export function listed(product: Product, amount: number): number | undefined {
  return catalog[product][amount]
}
export function lowest(product: Product) {
  const values = Object.values(catalog[product])
  return values.length ? Math.min(...values) : undefined
}
export const limits = () => [catalog.minimum, catalog.maximum]
export async function customPrice(product: Product, amount: number): Promise<{price: number}> {
  const result = await request('prices', {product, amount})
  if (!Number.isSafeInteger(result.price) || result.price <= 0) throw Error()
  return result
}

type Selection = Pick<Draft, 'gift'|'product'|'recipient'> & {amount: string}
const storageKey = 'starino.selection'
export function savedSelection(): Selection[] {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null')
    if (saved && ['stars', 'premium'].includes(saved.product) &&
        typeof saved.amount === 'string' && typeof saved.recipient === 'string' &&
        typeof saved.gift === 'boolean') return [saved]
  } catch { /* Storage may be unavailable in private browsing. */ }
  return []
}
export function saveSelection(item: Selection) {
  try { sessionStorage.setItem(storageKey, JSON.stringify(item)) }
  catch { /* Browsing remains available without storage. */ }
}
export function accountLink() {
  if (readPath() === 'login') return
  try { sessionStorage.setItem('starino.back', path(readPath())) }
  catch { /* The login form falls back to the home page. */ }
}
export function backPath(): string {
  try {
    const back = sessionStorage.getItem('starino.back')
    if (back && /^\/[a-z]*$/.test(back) && back !== '/login') return back
  } catch { /* No stored navigation. */ }
  return '/'
}
export function begin() {
  // ProductPage already saved the original digits and recipient as entered.
  accountLink()
  location.assign('/login')
}
