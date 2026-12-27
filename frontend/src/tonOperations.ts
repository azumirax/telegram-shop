import { coins, exact, scaled, toman } from './ton'

export const validReference = (value: string) => /^[A-Za-z0-9_-]{3,64}$/.test(value)

// The API uses integer milliseconds, basis points and parts per million.
// Limits here are safety ceilings. The active values come from the owner’s saved version.
export const limits = {
  max_age_ms: { name: 'عمر پیشنهاد خرید TON', scale: 3, cap: 5000, unit: 'ثانیه' },
  skew_ms: { name: 'اختلاف زمان دریافت', scale: 3, cap: 1000, unit: 'ثانیه' },
  timeout_ms: { name: 'مهلت پاسخ هر درخواست', scale: 3, cap: 3000, unit: 'ثانیه' },
  spread_bps: { name: 'فاصله خرید و فروش تتر (غیرفعال)', scale: 2, cap: 50, unit: '٪' },
  jump_bps: { name: 'جهش قیمت', scale: 2, cap: 200, unit: '٪' },
  slippage_pips: { name: 'لغزش تبدیل به TON', scale: 4, cap: 5000, unit: '٪' },
}
type Key = keyof typeof limits
export const keys = Object.keys(limits) as Key[]
export type Risk = Record<Key, string>
export const riskDisplay = (key: Key, value: string | number) => scaled(String(value), limits[key].scale)
export function riskValue(key: Key, value: string) {
  const number = exact(value, limits[key].scale)
  return number !== null && BigInt(number) > 0n && BigInt(number) <= BigInt(limits[key].cap) ? number : null
}

export const supplyFields = {
  nano: 'مقدار خالص دریافتی (TON)',
  usdt_micro: 'مقدار تتر خریداری شده (USDT)',
  purchase_toman: 'مبلغ خرید تتر بدون کارمزد (تومان)',
  reference_toman: 'نرخ مرجع هر تتر (تومان)',
  trade_toman: 'کارمزد معامله (تومان)',
  withdrawal_toman: 'هزینه برداشت (تومان)',
  conversion_toman: 'معادل هزینه تبدیل به TON (تومان)',
  other_toman: 'سایر هزینه‌ها (تومان)',
}
type Amount = keyof typeof supplyFields
export type Document = Record<Amount | 'source', string> & { method: 'ton' | 'usdt' }
export type Supply = Document & { reason: string }
export const conversion = (key: string) => ['usdt_micro', 'reference_toman', 'conversion_toman'].includes(key)
export const supplyLabel = (key: Amount, method: Document['method']) =>
  method === 'ton' && key === 'purchase_toman' ? 'مبلغ خرید تون بدون کارمزد (تومان)' : supplyFields[key]
export interface Stock { nano: string; held: string; cost: string }
export const supplyScale = (k: Amount) => k === 'nano' ? 9 : k === 'usdt_micro' ? 6 : 0
const max = 9223372036854775807n
const nano = 1_000_000_000n, micro = 1_000_000n
export const supplyTotal = (item: Document) => BigInt(item.purchase_toman) + BigInt(item.trade_toman) +
  BigInt(item.withdrawal_toman) + BigInt(item.conversion_toman) + BigInt(item.other_toman ?? '0')

export function parseDocument(form: Document): { value: Document } | { error: string } {
  const result = { ...form, source: form.source.trim() }
  for (const k of Object.keys(supplyFields) as Amount[]) {
    if (form.method === 'ton' && conversion(k)) { result[k] = '0'; continue }
    const scale = supplyScale(k)
    const amount = exact(form[k], scale)
    const fee = ['trade_toman', 'withdrawal_toman', 'conversion_toman', 'other_toman'].includes(k)
    if (amount === null || (!fee && amount === '0')) {
      return { error: '«' + supplyLabel(k, form.method) + '» رو بررسی کنین. ' +
        (scale ? 'تا ' + scale.toLocaleString('fa-IR') + ' رقم اعشار مجازه.' : 'تومان رو کامل بنویسین.') +
        (fee ? ' اگه هزینه نداشتین، صفر بنویسین.' : ' مقدار باید بیشتر از صفر باشه.') }
    }
    result[k] = amount
  }
  if (supplyTotal(result) > max) return { error: 'جمع هزینه‌ها خیلی زیاده. مبلغ‌ها رو بررسی کنین.' }
  return { value: result }
}

export function parseSupply(form: Supply): { value: Supply } | { error: string } {
  const result = parseDocument(form)
  return 'error' in result ? result : { value: { ...result.value, reason: form.reason.trim() } }
}

// Display rounds a unit price to the nearest toman. Totals use the receipt amounts directly.
function rounded(numerator: bigint, units: bigint) {
  return units === 0n ? '—' : toman(String((numerator + units / 2n) / units))
}
export function supplyRows(item: Supply) {
  const paid = BigInt(item.purchase_toman), units = BigInt(item.usdt_micro)
  const diff = paid * micro - BigInt(item.reference_toman) * units
  const abs = diff < 0n ? -diff : diff
  const difference = diff === 0n ? 'برابر با مرجع' :
    (abs < units ? 'زیر یک تومان' : rounded(abs, units)) + (diff > 0n ? ' بیشتر' : ' کمتر')
  const cost = supplyTotal(item)
  return [
    ['خالص دریافتی', coins(item.nano)],
    ...(item.method === 'ton' ? [['بهای خرید مستقیم تون', toman(item.purchase_toman)]] : [
    ['تتر خریداری شده', scaled(item.usdt_micro, 6) + ' USDT'],
    ['خرید هر تتر', rounded(paid * micro, units)], ['مرجع هر تتر', toman(item.reference_toman)],
    ['اختلاف هر تتر', difference], ['بهای خرید تتر', toman(item.purchase_toman)]]),
    ['کارمزد معامله', toman(item.trade_toman)], ['هزینه برداشت', toman(item.withdrawal_toman)],
    ...(item.method === 'ton' ? [] : [['هزینه تبدیل', toman(item.conversion_toman)]]),
    ['سایر هزینه‌ها', toman(item.other_toman ?? '0')], ['جمع هزینه‌های جانبی', toman(String(cost - paid))],
    ['جمع بهای تامین', toman(String(cost))], ['بهای هر TON', rounded(cost * nano, BigInt(item.nano))],
  ]
}
export function inventory(stock: Stock, item?: Supply) {
  const quantity = BigInt(stock.nano), cost = BigInt(stock.cost)
  const rows = [['موجودی ثبت شده', coins(stock.nano)], ['میانگین بهای هر TON', rounded(cost * nano, quantity)]]
  if (item) {
    rows.push(['موجودی بعد از ثبت', coins(String(quantity + BigInt(item.nano)))],
      ['میانگین جدید هر TON', rounded((cost + supplyTotal(item)) * nano, quantity + BigInt(item.nano))])
  }
  return rows
}
