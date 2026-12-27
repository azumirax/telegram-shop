import { parseDocument, supplyTotal, validReference, type Document } from './tonOperations'
import { exact, scaled, toman } from './ton'
import { number, type Stage } from './services'

export { supplyTotal }

export const kinds = {
  stars: 'استارز', premium: 'پرمیوم', giveaway_stars: 'بسته قرعه‌کشی استارز', giveaway_premium: 'بسته قرعه‌کشی پرمیوم',
}
export type Kind = keyof typeof kinds
export const products = Object.keys(kinds) as Kind[]
export const ceilings = {
  order_nano: ['سقف هر سفارش (TON)', 'حتی با تایید مالک، پرداخت بالاتر از این حد انجام نمی‌شه.'],
  auto_nano: ['سقف پرداخت خودکار (TON)', 'مبلغ بیشتر برای تایید جداگانه شما می‌مونه. صفر یعنی همه سفارش‌ها تایید می‌خوان.'],
  minute_nano: ['سقف یک دقیقه (TON)', 'مجموع پرداخت‌های یک دقیقه گذشته و همه رزروهای باز فرگمنت.'],
  hour_nano: ['سقف یک ساعت (TON)', 'چند سفارش کوچک هم با هم حساب می‌شن.'],
  day_nano: ['سقف یک روز (TON)', 'مجموع متحرک ۲۴ ساعت گذشته.'],
}
export const periods = ['minute_nano', 'hour_nano', 'day_nano'] as const
export const tolerance = {
  drift_bps: ['حداکثر اختلاف قیمت (٪)', 'تغییر هزینه بیشتر از این حد، همون سفارش رو متوقف می‌کنه. مبلغ مشتری بدون تاییدش تغییر نمی‌کنه.'],
}
export const circuit = {
  failures: ['تعداد خطاهای مالی پیاپی', 'با رسیدن به این تعداد خطا، پرداخت تازه متوقف می‌شه.'],
  window_seconds: ['بازه بررسی خطاها (ثانیه)', 'خطاهای پیاپی در این بازه حساب می‌شن.'],
  warn_bps: ['آستانه هشدار (٪)', 'با رسیدن مصرف به این درصد از سقف، هشدار می‌گیرین.'],
}
export const policyFields = { ...ceilings, ...tolerance, ...circuit }
export const pricing = {
  min_units: ['حداقل خرید', 'کمترین مقدار مجاز برای هر سفارش.'],
  max_units: ['حداکثر خرید', 'محدوده با پیشنهاد قابل خرید فرگمنت هم تطبیق داده می‌شه.'],
  markup_bps: ['سود درصدی (٪)', 'این درصد به هزینه پایه اضافه می‌شه.'],
  markup_toman: ['سود ثابت (تومان)', 'فقط یک بار به کل مبلغ سفارش اضافه می‌شه.'],
  max_fee_toman: ['سقف کارمزد (تومان)', 'پرداخت با کارمزد بالاتر انجام نمی‌شه.'],
  min_profit_toman: ['کف سود (تومان)', 'بعد از هزینه‌ها سنجیده می‌شه. فقط گزینه زیان‌ده متوقف می‌شه.'],
  quote_seconds: ['مهلت تایید (ثانیه)', 'بعد از این مدت قیمت و تایید تازه لازمه.'],
}
export const costs = {
  purchase_toman: ['اصل خرید', 'مبلغ واقعی خرید تتر یا تون، بدون هزینه‌های جداگانه.'],
  trade_toman: ['کارمزد خرید ارز', 'فقط هزینه‌ای که در اصل خرید حساب نشده.'],
  withdrawal_toman: ['برداشت و شبکه تامین', 'کارمزد رسیدن موجودی به کیف خرید.'],
  conversion_toman: ['هزینه تبدیل', 'هزینه تبدیل تتر به تون.'],
  other_toman: ['سایر هزینه‌ها', 'هزینه‌هایی که جای دیگه حساب نکردین.'],
}
export const supplyFields = {
  nano: ['مقدار خالص TON', 'مقدار واقعی دریافتی بعد از هزینه‌ها.'],
  usdt_micro: ['تتر خریداری‌شده', 'مقدار تتر خریداری‌شده برای این نوبت تامین.'],
  reference_toman: ['نرخ مرجع هر تتر', 'فقط برای محاسبه اختلاف قیمت تهیه ارز.'],
  ...costs,
}
export type Product = Record<keyof typeof pricing, string> & { enabled: boolean }
export type Policy = Record<keyof typeof policyFields, string> & { products: Record<Kind, Product> }
export type Supply = Document
export interface Order {
  id: string; kind: Kind; amount: string; winners: string | null; recipient: string; total: string; nano: string
  state: Stage; at: string; needs_approval: boolean; reason: string; fee_estimate: string
  cost: string | null; fee: string | null; fee_units: string | null; profit: string | null; extras: string | null
  breakdown: Record<string, string> | null
}
export const actions = {
  configure: 'تغییر تنظیمات', resume: 'ازسرگیری پرداخت‌ها', approve: 'تایید همین سفارش',
  reject: 'رد پیش از ارسال', supply: 'ثبت تامین آزمایشی',
}
export interface SalesReport {
  trial: true; connected: false; revision: string; paused: boolean; cause: string; at: string | null
  stock: { nano: string; held: string; cost: string }
  used: Record<typeof periods[number], string>; value: Policy; orders: Order[]
  history: { at: string; revision: string; action: string; reason: string; value: Policy; paused: boolean }[]
  supplies: (Supply & { reason: string; at: string })[]
}
export interface Change {
  action: keyof typeof actions
  revision: string
  reason: string
  confirmed: true
  order_id?: string
  value?: Policy
  supply?: Supply
}
export interface ReviewRow { label: string; before: string; after: string }
export function salesLink(hash: string) {
  const hit = /^#sales(?:\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(\/status)?)?$/i.exec(hash)
  return hit ? { id: hit[1]?.toLowerCase() ?? '', status: !!hit[2] } : undefined
}

export const scale = (key: string) => key.endsWith('nano') ? 9 : key.endsWith('_bps') ? 2 : key === 'usdt_micro' ? 6 : 0
const decimal = (key: string, n: string) => scale(key) ? scaled(n, scale(key)) : n
const persian = (s: string) => s.replace(/[0-9]/g, c => '۰۱۲۳۴۵۶۷۸۹'[+c]).replace('.', '٫')
export const display = (key: string, n: string) => scale(key) ? persian(decimal(key, n)) : number(n)
export const ton = (v: string | null) => v == null ? '—' : display('nano', v) + ' TON'
export const remainder = (value: string, used: string) => BigInt(value) > BigInt(used) ? String(BigInt(value) - BigInt(used)) : '0'
export const unit = (kind: Kind) => kind === 'stars' ? 'استارز' : kind === 'premium' ? 'ماه' : 'برنده'
export const payment = (order: Order) => order.kind.endsWith('premium')
  ? number(order.amount) + ' ماه' : number(order.amount) + ' استارز'
export const supplyMethod = (method: string) => method === 'ton' ? 'خرید مستقیم تون' : 'خرید تتر و تبدیل به تون'
export function difference(value: Supply) {
  if (value.method === 'ton') return '—'
  const micros = BigInt(value.purchase_toman) * 1_000_000n - BigInt(value.reference_toman) * BigInt(value.usdt_micro)
  return (micros < 0n ? '−' : '') + display('usdt_micro', String(micros < 0n ? -micros : micros)) + ' تومان'
}

export const keys = <T extends object>(obj: T) => Object.keys(obj) as (keyof T & string)[]
function edit<K extends string>(fields: Record<K, string[]>, raw: Record<NoInfer<K>, string>) {
  const result = {} as Record<K, string>
  for (const k of keys(fields)) result[k] = decimal(k, raw[k])
  return result
}
export function draft(value: Policy) {
  const data = {} as Record<Kind, Product>
  for (const kind of products) {
    const v = value.products[kind]
    data[kind] = { ...edit(pricing, v), enabled: v.enabled }
  }
  return { ...edit(policyFields, value), products: data }
}
function parse<K extends string>(fields: Record<K, string[]>, form: Record<NoInfer<K>, string>) {
  const result = {} as Record<K, string>
  for (const key of keys(fields)) {
    const value = exact(form[key], scale(key))
    if (value == null) throw new Error('مقدار «' + fields[key][0] + '» رو بررسی کنین.' +
      (scale(key) ? ' تا ' + number(String(scale(key))) + ' رقم اعشار مجازه.' : ' عدد صحیح بنویسین.'))
    result[key] = value
  }
  return result
}
export function validate(form: Policy): Policy {
  const limits = parse(policyFields, form)
  for (const key of keys({ ...ceilings, ...circuit })) {
    if (limits[key] === '0' && key !== 'auto_nano') throw new Error('«' + policyFields[key][0] + '» رو بیشتر از صفر تنظیم کنین.')
  }
  if (BigInt(limits.auto_nano) > BigInt(limits.order_nano)) throw new Error('سقف خودکار از سقف هر سفارش بیشتره.')
  let preceding = BigInt(limits.order_nano)
  for (const k of periods) {
    if (BigInt(limits[k]) < preceding) throw new Error('سقف‌های سفارش، دقیقه، ساعت و روز رو از کم به زیاد تنظیم کنین.')
    preceding = BigInt(limits[k])
  }
  if (BigInt(limits.drift_bps) > 10000n) throw new Error('اختلاف مجاز قیمت حداکثر ۱۰۰ درصده.')
  if (BigInt(limits.failures) >= 2n ** 31n || BigInt(limits.window_seconds) >= 2n ** 31n)
    throw new Error('بازه یا تعداد خطاهای مالی بیش از حد بزرگه.')
  if (BigInt(limits.warn_bps) > 10000n) throw new Error('آستانه هشدار حداکثر ۱۰۰ درصده.')
  const data = {} as Record<Kind, Product>
  for (const kind of products) {
    const raw = form.products[kind]
    const value = parse(pricing, raw)
    if (BigInt(value.quote_seconds) >= 2n ** 31n) throw new Error(kinds[kind] + ' · مهلت تایید بیش از حد طولانیه.')
    const low = BigInt(value.min_units), high = BigInt(value.max_units)
    if (raw.enabled) {
      const prefix = kinds[kind] + ' · '
      if (!low || low > high) throw new Error(prefix + 'بازه خرید رو بررسی کنین.')
      if (kind === 'stars' && (low < 50n || high > 10000000n)) throw new Error(prefix + 'از ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ استارز مجازه.')
      if (kind === 'premium' && ![3n, 6n, 12n].some(n => low <= n && high >= n)) throw new Error(prefix + 'دوره ۳، ۶ یا ۱۲ ماهه لازمه.')
      if (kind.startsWith('giveaway') && high > (kind === 'giveaway_stars' ? 10000n : 24000n))
        throw new Error(prefix + 'تعداد برنده‌ها بیشتر از حد مجازه.')
      if (value.quote_seconds === '0') throw new Error(prefix + 'مهلت تایید باید بیشتر از صفر باشه.')
      if ((value.markup_bps === '0') === (value.markup_toman === '0')) throw new Error(prefix + 'یک نوع سود مثبت انتخاب کنین.')
    }
    data[kind] = { ...value, enabled: raw.enabled }
  }
  return { ...limits, products: data }
}
export function changes(before: Policy, after: Policy) {
  const rows: ReviewRow[] = []
  function add(key: string, label: string, previous: string, next: string) {
    if (previous !== next) rows.push({ label, before: display(key, previous), after: display(key, next) })
  }
  for (const key of keys(policyFields)) add(key, policyFields[key][0], before[key], after[key])
  for (const kind of products) {
    const a = before.products[kind], b = after.products[kind]
    const prefix = kinds[kind] + ' · '
    if (a.enabled !== b.enabled) rows.push({ label: prefix + 'فروش', before: a.enabled ? 'روشن' : 'خاموش', after: b.enabled ? 'روشن' : 'خاموش' })
    for (const key of keys(pricing)) add(key, prefix + pricing[key][0] + (key.endsWith('_units') ? ' (' + unit(kind) + ')' : ''), a[key], b[key])
  }
  return rows
}
export function parseSupply(form: Supply): Supply {
  if (!validReference(form.source.trim())) throw new Error('شناسه تامین رو با حروف انگلیسی، عدد، خط تیره یا زیرخط وارد کنین.')
  const parsed = parseDocument(form)
  if ('error' in parsed) throw new Error(parsed.error)
  return parsed.value
}
export function supplyRows(value: Supply) {
  return [
    ['شناسه تامین', value.source], ['روش تهیه', supplyMethod(value.method)], ['مقدار خالص', ton(value.nano)],
    ...(value.method === 'usdt' ? [['تتر خریداری‌شده', display('usdt_micro', value.usdt_micro)],
      ['نرخ مرجع هر تتر', toman(value.reference_toman)], ['اختلاف با نرخ مرجع', difference(value)]] : []),
    ...keys(costs).map(k => [costs[k][0], toman(value[k])]), ['جمع هزینه تامین', toman(String(supplyTotal(value)))],
  ]
}
