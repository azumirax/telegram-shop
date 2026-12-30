import { parseDocument, supplyTotal, validReference, type Document } from './tonOperations'
import { exact, scaled, toman } from './ton'
import { number, type Stage } from './services'

export { supplyTotal }

export const kinds = {
  stars: 'استارز', premium: 'پرمیوم', giveaway_stars: 'بسته قرعه‌کشی استارز', giveaway_premium: 'بسته قرعه‌کشی پرمیوم',
}
export type Kind = keyof typeof kinds
export const products = Object.keys(kinds) as Kind[]
export const shared = { limits: 'محدودیت‌ها', drift: 'کنترل تغییر قیمت', circuit: 'توقف خودکار' }
export const sections = { ...shared, ...kinds, direct: 'قیمت خرید مستقیم مشتری' }
export type SalesSection = keyof typeof sections
export const directRows = {
  stars: 'استارز', premium_3: 'پرمیوم ۳ ماهه', premium_6: 'پرمیوم ۶ ماهه', premium_12: 'پرمیوم ۱۲ ماهه',
}
export const directPrices = {
  profit_bps: ['سود (٪)'], floor_toman: ['حداقل سود کل سفارش (تومان)'], buffer_bps: ['حاشیه نوسان (٪)'],
}
export const directFields = {
  refresh_minutes: ['فاصله دریافت نرخ (دقیقه)', 'از ۱ تا ۱۴۴۰ دقیقه. بدون نرخ تازه، پیشنهاد جدید صادر نمی‌شه.'],
  reserve_nano: ['حداقل ذخیره (TON)', 'این مقدار از موجودی تامین برای فروش مستقیم خرج نمی‌شه.'],
  low_nano: ['هشدار کمبود (TON)', 'وقتی موجودی آزاد به این مقدار یا کمتر برسه هشدار می‌گیرین.'],
}
export const ceilings = {
  order_nano: ['سقف هر سفارش (TON)', 'حتی با تایید مالک، پرداخت بالاتر از این حد انجام نمی‌شه.'],
  auto_nano: ['سقف پرداخت خودکار (TON)', 'خرید مستقیم مشتری فقط تا این سقف ممکنه. صفر یعنی این مسیر بسته‌ست.'],
  minute_nano: ['سقف یک دقیقه (TON)', 'مجموع پرداخت‌های یک دقیقه گذشته و همه رزروهای باز فرگمنت.'],
  hour_nano: ['سقف یک ساعت (TON)', 'چند سفارش کوچک هم با هم حساب می‌شن.'],
  day_nano: ['سقف یک روز (TON)', 'مجموع متحرک ۲۴ ساعت گذشته.'],
}
export const periods = ['minute_nano', 'hour_nano', 'day_nano'] as const
export const tolerance = {
  drift_bps: ['حداکثر اختلاف قیمت (٪)', 'فقط برای روش قبلی آزمایش. قیمت خرید مستقیم مشتری تا ۶۰ ثانیه ثابته.'],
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
type Direct = Record<keyof typeof directFields, string> & Record<keyof typeof directRows, Record<keyof typeof directPrices, string>>
export type Policy = Record<keyof typeof policyFields, string> & { products: Record<Kind, Product>; direct: Direct }
export type Supply = Document
export interface Order {
  id: string; kind: Kind; amount: string; winners: string | null; recipient: string; total: string; nano: string
  state: Stage; at: string; needs_approval: boolean; reason: string; fee_estimate: string
  cost: string | null; fee: string | null; fee_units: string | null; profit: string | null; extras: string | null
  receipt?: string | null
  revision?: string
  completion?: 'chain_and_accepted' | 'independent_receipt' | null
  pricing?: { rate_source: string; rate_toman: string; rate_at: string; book: string; replacement: string; cost: string } | null
  earnings?: { sale_profit: string; inventory_gain: string } | null
  breakdown: Record<string, string> | null
}
export const actions = {
  configure: 'تغییر تنظیمات', resume: 'ازسرگیری پرداخت‌ها', approve: 'تایید همین سفارش',
  reject: 'رد پیش از ارسال', supply: 'ثبت تامین آزمایشی',
}
export type Patch = Partial<Record<keyof typeof policyFields, string>> | Product | Direct
export interface SalesMemory {
  scope?: string
  draft?: { changes: Partial<Record<SalesSection, Patch>>; fixed: Record<Kind, boolean>; current?: SalesSection }
  uncertain?: { change_id: string; revision: string; section: SalesSection; snapshot: string }
}
export interface SalesReport {
  ready: boolean; completed: SalesSection[]
  products?: Partial<Record<'stars' | 'premium', boolean>>
  trial: boolean; setup?: boolean; sales_revision?: string; connected: boolean; revision: string; paused: boolean; cause: string; at: string | null
  stock: { nano: string; held: string; cost: string }
  used: Record<typeof periods[number], string>; value: Policy; orders: Order[]
  history: { at: string; revision: string; action: string; reason: string; value: Policy; paused: boolean
    completed: SalesSection[]; change_id: string | null; section: SalesSection | null }[]
  supplies: (Supply & { reason: string; at: string })[]
}
export interface Change {
  trial?: boolean
  sales_revision?: string
  action: keyof typeof actions
  revision: string
  reason: string
  confirmed: true
  order_id?: string
  section?: SalesSection
  change_id?: string
  value?: Patch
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
export const rateLabel = (v: string) => persian(v) + ' تومان برای هر TON'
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
  return { ...edit(policyFields, value), products: data, direct: convertDirect(value.direct, false) }
}
export class FieldError extends Error {
  constructor(readonly key: string, message: string) { super(message) }
}
function parse<K extends string>(fields: Record<K, string[]>, form: Record<NoInfer<K>, string>, prefix = '') {
  const result = {} as Record<K, string>
  for (const key of keys(fields)) {
    const value = exact(form[key], scale(key))
    if (value == null) throw new FieldError(prefix + key, scale(key)
      ? 'عدد مثبت یا صفر با حداکثر ' + number(String(scale(key))) + ' رقم اعشار بنویسین.'
      : 'عدد صحیح مثبت یا صفر بنویسین.')
    result[key] = value
  }
  return result
}

function convertDirect(value: Direct, submit: boolean): Direct {
  const result = { ...value, ...(submit ? parse(directFields, value) : edit(directFields, value)) }
  if (submit && (result.refresh_minutes === '0' || BigInt(result.refresh_minutes) > 1440n))
    throw new FieldError('refresh_minutes', 'فاصله دریافت نرخ باید از ۱ تا ۱۴۴۰ دقیقه باشه.')
  for (const row of keys(directRows)) {
    result[row] = submit ? parse(directPrices, value[row], row + '.') : edit(directPrices, value[row])
    if (submit) for (const key of ['profit_bps', 'buffer_bps'] as const)
      if (BigInt(result[row][key]) > 10000n) throw new FieldError(row + '.' + key, 'حداکثر ۱۰۰ درصد مجازه.')
  }
  return result
}

export function sectionValue(policy: Policy, section: SalesSection): Patch {
  if (section === 'direct') return policy.direct
  if (section in kinds) return { ...policy.products[section as Kind] }
  const fields = section === 'limits' ? ceilings : section === 'drift' ? tolerance : circuit
  return Object.fromEntries(keys(fields).map(key => [key, policy[key]]))
}
export function applyPatch(policy: Policy, section: SalesSection, patch: Patch) {
  if ('refresh_minutes' in patch) policy.direct = patch
  else if ('enabled' in patch) policy.products[section as Kind] = { ...patch }
  else Object.assign(policy, patch)
}

export function validate(form: Policy, section: SalesSection, fixed = false): Patch {
  if (section === 'direct') return convertDirect(form.direct, true)
  if (section === 'limits') {
    const v = parse(ceilings, form)
    if (v.order_nano === '0') throw new FieldError('order_nano', 'سقف هر سفارش باید بیشتر از صفر باشه.')
    if (BigInt(v.auto_nano) > BigInt(v.order_nano))
      throw new FieldError('auto_nano', 'سقف خودکار نباید از سقف هر سفارش بیشتر باشه.')
    let previous: keyof typeof ceilings = 'order_nano'
    for (const key of periods) {
      if (BigInt(v[key]) < BigInt(v[previous]))
        throw new FieldError(key, 'این سقف نباید از ' + ceilings[previous][0] + ' کمتر باشه.')
      previous = key
    }
    return v
  }
  if (section === 'drift') {
    const v = parse(tolerance, form)
    if (BigInt(v.drift_bps) > 10000n) throw new FieldError('drift_bps', 'اختلاف مجاز قیمت حداکثر ۱۰۰ درصده.')
    return v
  }
  if (section === 'circuit') {
    const v = parse(circuit, form)
    for (const key of keys(circuit)) {
      if (v[key] === '0') throw new FieldError(key, 'مقدار باید بیشتر از صفر باشه.')
      if (BigInt(v[key]) >= 2n ** 31n) throw new FieldError(key, 'عدد وارد شده بیش از حد بزرگه.')
    }
    if (BigInt(v.warn_bps) > 10000n) throw new FieldError('warn_bps', 'آستانه هشدار حداکثر ۱۰۰ درصده.')
    return v
  }
  const raw = form.products[section]
  const value = { ...parse(pricing, raw), enabled: raw.enabled }
  if (BigInt(value.quote_seconds) >= 2n ** 31n) throw new FieldError('quote_seconds', 'مهلت تایید بیش از حد طولانیه.')
  if (raw.enabled) {
    const low = BigInt(value.min_units), high = BigInt(value.max_units)
    if (!low) throw new FieldError('min_units', 'حداقل خرید باید بیشتر از صفر باشه.')
    if (low > high) throw new FieldError('max_units', 'حداکثر خرید از حداقل خرید کمتره.')
    if (section === 'stars' && (low < 50n || high > 10000000n))
      throw new FieldError(low < 50n ? 'min_units' : 'max_units', 'از ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ استارز مجازه.')
    if (section === 'premium' && ![3n, 6n, 12n].some(n => low <= n && high >= n))
      throw new FieldError(low > 12n ? 'min_units' : 'max_units', 'دوره ۳، ۶ یا ۱۲ ماهه باید در این بازه باشه.')
    if (section.startsWith('giveaway') && high > (section === 'giveaway_stars' ? 10000n : 24000n))
      throw new FieldError('max_units', 'تعداد برنده‌ها بیشتر از حد مجازه.')
    if (!section.startsWith('giveaway') && [value.markup_bps, value.markup_toman, value.quote_seconds, value.min_profit_toman].every(v => v === '0'))
      return value
    if (value.quote_seconds === '0') throw new FieldError('quote_seconds', 'مهلت تایید باید بیشتر از صفر باشه.')
    if ((value.markup_bps === '0') === (value.markup_toman === '0'))
      throw new FieldError(fixed ? 'markup_toman' : 'markup_bps', 'یک نوع سود مثبت انتخاب کنین.')
  }
  return value
}
export function changes(before: Policy, after: Policy, initial?: SalesSection) {
  const rows: ReviewRow[] = []
  function add(key: string, label: string, previous: string, next: string, first: boolean) {
    if (first || previous !== next) rows.push({ label, before: first ? 'ثبت نشده' : display(key, previous), after: display(key, next) })
  }
  for (const k of keys(policyFields)) {
    const first = initial === (k in ceilings ? 'limits' : k in tolerance ? 'drift' : 'circuit')
    add(k, policyFields[k][0], before[k], after[k], first)
  }
  for (const k of keys(directFields)) add(k, directFields[k][0], before.direct[k], after.direct[k], initial === 'direct')
  for (const row of keys(directRows)) for (const k of keys(directPrices))
    add(k, directRows[row] + ' · ' + directPrices[k][0], before.direct[row][k], after.direct[row][k], initial === 'direct')
  for (const kind of products) {
    const a = before.products[kind], b = after.products[kind]
    const prefix = kinds[kind] + ' · '
    if (a.enabled !== b.enabled || initial === kind) rows.push({ label: prefix + 'فروش آزمایشی',
      before: initial === kind ? 'ثبت نشده' : a.enabled ? 'روشن' : 'خاموش', after: b.enabled ? 'روشن' : 'خاموش' })
    for (const key of keys(pricing)) add(key, prefix + pricing[key][0] + (key.endsWith('_units') ? ' (' + unit(kind) + ')' : ''), a[key], b[key], initial === kind)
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
