import { packages, periods, priceFor, type Product } from './catalog'
import { infoPages, infoTitles, faq } from './info'

// Set only by the loopback runner. An exported review file never connects.
export const connected = location.hostname === '127.0.0.1' &&
  !!document.querySelector('meta[name=starino-private][content=local]')

export async function api<T>(path: string, data?: object, method?: string): Promise<T> {
  if (!connected) throw Error('اتصال به سرویس محلی فعال نیست.')
  const binary = data instanceof Blob
  const response = await fetch('/api/' + path, {
    method: method ?? (data ? 'POST' : 'GET'),
    headers: {
      'X-Starino': '1',
      'Content-Type': binary ? 'application/octet-stream' : 'application/json',
    },
    body: binary ? data : JSON.stringify(data),
    cache: 'no-store', credentials: 'same-origin', redirect: 'error',
    signal: AbortSignal.timeout(12000),
  })
  const result = await response.json()
  if (!response.ok) throw Error(result.message || 'درخواست انجام نشد.')
  return result
}
export function problem(error: unknown) {
  return error instanceof Error && /[آ-ی]/.test(error.message)
    ? error.message : 'ارتباط با سرویس برقرار نشد. دوباره تلاش کنید.'
}

type Catalog = Record<Product, Record<number, number>> & {
  minimum: number; maximum: number
  pages: Record<string, {article: typeof infoPages[string]}>
}
let catalog: Catalog
export async function loadCatalog() {
  catalog = await api<Catalog>('catalog')
  for (const [slug, entry] of Object.entries(catalog.pages)) {
    if (!Object.hasOwn(infoPages, slug)) continue
    Object.assign(infoPages[slug], entry.article)
    infoTitles[slug] = entry.article.title
    if (slug === 'faq') faq.splice(0,faq.length,...entry.article.sections)
  }
  infoPages.privacy.sections[0][1] = 'فقط اطلاعات ساختگی وارد کنید. حساب، سفارش و تصویر آزمایشی در پایگاه خصوصی این نمونه ذخیره می‌شوند.'
}
export function choices(product: Product) {
  if (connected) return Object.keys(catalog[product]).map(Number)
  return product === 'stars' ? packages : periods
}
export function listed(product: Product, amount: number): number | undefined {
  return connected ? catalog[product][amount] : priceFor(product, amount)
}
export function lowest(product: Product) {
  const values = choices(product).map(n => listed(product,n)!)
  return values.length ? Math.min(...values) : undefined
}
export function limits() {
  return connected ? [catalog.minimum,catalog.maximum] : [50,10000000]
}
