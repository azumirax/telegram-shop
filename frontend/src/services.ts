import { exact, scaled } from './ton'

export const services = {
  stars: ['استارز', 'استارز'], premium: ['تلگرام پرمیوم', 'ماه'], gift: ['گیفت', 'هدیه'],
  boost: ['بوست', 'بوست'], reaction: ['ری‌اکشن استارزی', 'استارز'],
}
export type Service = keyof typeof services
export const providers = { 'trial-a': 'شبیه‌ساز اول', 'trial-b': 'شبیه‌ساز دوم' }
export const access = { min_units: 'حداقل خرید', max_units: 'حداکثر خرید', stock: 'موجودی کل' }
export const pricing = {
  unit_cost: 'هزینه تامین هر واحد (تومان)', fee: 'کارمزد سفارش (تومان)',
  max_fee_toman: 'سقف کارمزد (تومان)', min_profit_toman: 'حداقل سود (تومان)', quote_seconds: 'اعتبار پیش‌فاکتور (ثانیه)',
}
const amounts = {
  ...access, ...pricing, markup_toman: 'سود ثابت هر سفارش (تومان)', markup_bps: 'سود درصدی (٪)',
  timeout_seconds: 'مهلت پاسخ (ثانیه)',
}
type Field = keyof typeof amounts
export type Terms = Record<Field, string> & { enabled: boolean; provider: keyof typeof providers }
export interface Snapshot { revision: string; trial: true; has_key: boolean; value: Terms }
export interface Change extends Snapshot { reason: string; at: string; by_self: boolean }
export interface Status { revision: string; provider: Terms['provider']; mode: 'simulation' | 'disabled'; connected: false; has_key: boolean }
export const stages = {
  quoted: 'پیش‌فاکتور', reserved: 'در انتظار تحویل', unknown: 'نتیجه نامشخص', delivered: 'تحویل شد',
  failed: 'ناموفق', cancelled: 'لغو شد', expired: 'مهلت تموم شد',
}
export type Stage = keyof typeof stages
export interface Order {
  receipt: string | null; events: { state: Stage; at: string; reason: string }[]
  id: string; state: Stage; at: string; reason: string; total: string; units: string; revision: string
  provider: Terms['provider']; cost: string | null; fee: string | null; profit: string | null
}
export interface Report { available: string; committed: string; more: boolean; items: Order[] }
export const number = (value: string) => BigInt(value).toLocaleString('fa-IR')
export function draft(value: Terms) {
  return { ...value, markup_bps: scaled(value.markup_bps, 2) }
}
export function validate(service: Service, form: Terms, fixed: boolean): { value?: Terms; error?: string } {
  const value = { ...form }
  for (const key of Object.keys(amounts) as Field[]) {
    if (key === (fixed ? 'markup_bps' : 'markup_toman')) {
      value[key] = '0'
      continue
    }
    const v = exact(form[key], key === 'markup_bps' ? 2 : 0)
    const zero = ['stock', 'fee', 'max_fee_toman', 'min_profit_toman'].includes(key)
    if (v == null || (!zero && v === '0')) return { error: '«' + amounts[key] + '» رو بررسی کنین. ' +
      (key === 'markup_bps' ? 'درصد مثبت با حداکثر دو رقم اعشار بنویسین.' :
       zero ? 'عدد صحیح صفر یا بیشتر بنویسین.' : 'عدد صحیح بیشتر از صفر بنویسین.') }
    value[key] = v
  }
  if (BigInt(value.timeout_seconds) > 60n) return { error: 'مهلت پاسخ باید بین ۱ و ۶۰ ثانیه باشه.' }
  if (BigInt(value.quote_seconds) > 2147483647n) return { error: 'اعتبار پیش‌فاکتور بیش از حد زیاده.' }
  if (BigInt(value.fee) > BigInt(value.max_fee_toman)) return { error: 'کارمزد سفارش از سقف کارمزد بیشتره.' }
  const low = BigInt(value.min_units), high = BigInt(value.max_units)
  if (low > high) return { error: 'حداکثر خرید از حداقل کمتره.' }
  if (service === 'stars' && value.enabled && value.provider === 'trial-b' && (low < 50n || high > 10000000n))
    return { error: 'برای شبیه‌ساز دوم، بازه خرید استارز رو بین ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ تنظیم کنین.' }
  if (service === 'gift' && (low !== 1n || high !== 1n)) return { error: 'هر سفارش فقط یک هدیه داره.' }
  if (service === 'premium' && value.enabled && ![3n, 6n, 12n].some(v => low <= v && high >= v))
    return { error: 'بازه خرید باید دست‌کم یکی از دوره‌های ۳، ۶ یا ۱۲ ماهه رو پوشش بده.' }
  return { value }
}
export function fields(value: Terms) {
  return {
    'فروش آزمایشی': value.enabled ? 'روشن' : 'خاموش', 'تامین‌کننده': providers[value.provider],
    ...Object.fromEntries((Object.keys(amounts) as Field[]).map(key => [amounts[key],
      key === 'markup_bps' ? scaled(value[key], 2).replace(/[0-9]/g, c => '۰۱۲۳۴۵۶۷۸۹'[+c]).replace('.', '٫') : number(value[key])])),
  } as Record<string, string>
}
export function changes(saved: Snapshot, value: Terms, action: 'keep' | 'replace' | 'remove') {
  const before = fields(saved.value), after = fields(value)
  if (action === 'replace' || (saved.has_key && (action === 'remove' || value.provider !== saved.value.provider))) {
    before['کلید اتصال'] = saved.has_key ? 'ذخیره شده' : 'بدون کلید'
    after['کلید اتصال'] = action === 'replace' ? 'کلید ساختگی جدید' : 'حذف از نسخه بعدی'
  }
  return Object.keys(after).filter(k => after[k] !== before[k]).map(k => ({ label:k, before:before[k], after:after[k] }))
}

export function serviceLink(hash: string) {
  const match = /^#services(?:\/([a-z]+)(\/orders)?)?$/.exec(hash)
  if (!match || (match[1] && !Object.hasOwn(services, match[1]))) return
  return { service: (match[1] || 'stars') as Service, section: match[2] ? 'finance' as const : 'settings' as const }
}
