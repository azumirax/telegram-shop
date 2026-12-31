import { ApiError } from './api'
import { latin } from './business'

// All domain amounts cross the wire as base-10 strings. Never round nanoTON via Number.
export function scaled(value: string, scale: number) {
  const digits = value.padStart(scale + 1, '0')
  const fraction = digits.slice(-scale).replace(/0+$/, '')
  return digits.slice(0, -scale) + (fraction ? '.' + fraction : '')
}

export function exact(value: string, scale = 0) {
  const raw = latin(value).replace('٫', '.')
  if (!/^[0-9]{1,19}(\.[0-9]+)?$/.test(raw)) return null
  const [whole, tail = ''] = raw.split('.')
  if (tail.length > scale) return null
  const n = BigInt(whole + tail.padEnd(scale, '0'))
  return n <= 9223372036854775807n ? String(n) : null
}

export const coins = (v: string | null) => v == null ? '—' : scaled(v, 9) + ' TON'
export const toman = (v: string | null) => v == null ? '—' : BigInt(v).toLocaleString('fa-IR') + ' تومان'
export function failureText(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 401) return 'دوباره وارد پنل بشین.'
    if (error.status === 403) return 'به این بخش دسترسی ندارین. از مالک بخواین دسترسی‌تون رو بررسی کنه.'
    if (error.status === 409) return 'تنظیمات عوض شده. آخرین نسخه رو بگیرین و دوباره بررسی کنین.'
    if (error.status === 422) return 'اطلاعات کامل نیست. عددها و واحدها رو بررسی کنین.'
  }
  return 'ارتباط با سرور قطع شد. کمی بعد دوباره امتحان کنین.'
}
export const denied = (error: unknown) => error instanceof ApiError && [401, 403].includes(error.status)

export interface Pricing {
  min_nano: string
  max_nano: string
  markup_bps: string
  markup_toman: string
  max_fee_toman: string
  min_profit_toman: string
  quote_seconds: string
  max_age_seconds: string
  refresh_minutes: string
}
export interface Terms {
  pricing: Pricing | null
  sale_enabled: boolean
  deposit_enabled: boolean
  reserve_nano: string
  low_stock_nano: string
  deposit_seconds: string | null
  deposit_min_nano: string | null
  deposit_max_nano: string | null
}
export interface Snapshot { trial: boolean; revision: string; value: Terms; trial_defaults?: Terms }
export const risk = {
  refresh_minutes: 'فاصله دریافت نرخ (دقیقه)',
  max_age_seconds: 'حداکثر عمر نرخ (ثانیه)',
  quote_seconds: 'مهلت تایید خرید (ثانیه)',
  max_fee_toman: 'سقف کارمزد (تومان)',
  min_profit_toman: 'حداقل سود (تومان)',
}
export const limits = {
  min_nano: 'حداقل خرید (TON)',
  max_nano: 'حداکثر خرید (TON)',
  reserve_nano: 'ذخیره کارمزد (TON)',
  low_stock_nano: 'هشدار کمبود موجودی (TON)',
  deposit_min_nano: 'حداقل واریز (TON)',
  deposit_max_nano: 'حداکثر واریز (TON)',
  deposit_seconds: 'مهلت واریز (ثانیه)',
}
export const options = { sale_enabled: 'فروش آزمایشی', deposit_enabled: 'واریز آزمایشی' }
const fields = { ...risk, ...limits, markup_bps: 'سود درصدی (٪)', markup_toman: 'سود ثابت هر سفارش (تومان)' }
type Key = keyof typeof fields
type Draft = Record<Key, string> & Pick<Terms, keyof typeof options>
const keys = Object.keys(fields) as Key[]
const scale = (key: Key) => key.endsWith('_nano') ? 9 : key === 'markup_bps' ? 2 : 0
export function draft(value: Terms): Draft {
  const data = { ...value, ...value.pricing }
  const form: Draft = {
    sale_enabled: value.sale_enabled, deposit_enabled: value.deposit_enabled,
    min_nano: '', max_nano: '', markup_bps: '', markup_toman: '',
    reserve_nano: '', low_stock_nano: '', deposit_min_nano: '', deposit_max_nano: '', deposit_seconds: '',
    refresh_minutes: '', max_age_seconds: '', quote_seconds: '', min_profit_toman: '', max_fee_toman: '',
  }
  for (const key of keys) {
    const v = data[key]
    if (v != null) form[key] = scale(key) ? scaled(v, scale(key)) : v
  }
  return form
}

export function changes(previous: Terms, current: Terms) {
  const a = draft(previous), b = draft(current)
  const labels = { ...fields, ...options }
  const display = (v: string | boolean) => typeof v === 'boolean' ? (v ? 'روشن' : 'خاموش') : (v || 'خالی')
  return (Object.keys(labels) as (keyof Draft)[]).filter(k => a[k] !== b[k])
    .map(k => ({ key: k, label: labels[k], before: display(a[k]), after: display(b[k]) }))
}

export function validate(form: Draft, fixed: boolean): { value?: Terms; error?: string } {
  const values = {} as Record<Key, string>
  for (const key of keys) {
    if (key === (fixed ? 'markup_bps' : 'markup_toman')) {
      values[key] = '0'
      continue
    }
    if (key.startsWith('deposit_') && !form.deposit_enabled && !form[key].trim()) continue
    const v = exact(form[key], scale(key))
    const zero = ['max_fee_toman', 'min_profit_toman', 'reserve_nano', 'low_stock_nano'].includes(key)
    if (v == null || (!zero && v === '0'))
      return { error: '«' + fields[key] + '» رو درست وارد کنین. ' +
        (scale(key) ? 'تا ' + scale(key).toLocaleString('fa-IR') + ' رقم اعشار مجازه.' : 'عدد صحیح بنویسین.') +
        (zero ? '' : ' عدد باید بیشتر از صفر باشه.') }
    if ((key.endsWith('_seconds') || key.endsWith('_minutes')) && BigInt(v) > 2147483647n)
      return { error: '«' + fields[key] + '» بیش از حد بزرگه. عدد کوچیک‌تری وارد کنین.' }
    values[key] = v
  }
  if (BigInt(values.min_nano) > BigInt(values.max_nano)) return { error: 'حداکثر خرید از حداقل کمتره. بازه خرید رو بررسی کنین.' }
  if (values.deposit_min_nano && values.deposit_max_nano && BigInt(values.deposit_min_nano) > BigInt(values.deposit_max_nano))
    return { error: 'حداکثر واریز از حداقل کمتره. بازه واریز رو بررسی کنین.' }
  const { reserve_nano, low_stock_nano, deposit_min_nano, deposit_max_nano, deposit_seconds, ...pricing } = values
  return { value: { pricing, sale_enabled: form.sale_enabled, deposit_enabled: form.deposit_enabled,
    reserve_nano, low_stock_nano, deposit_min_nano: deposit_min_nano ?? null, deposit_max_nano: deposit_max_nano ?? null,
    deposit_seconds: deposit_seconds ?? null } }
}
