import { date, digits, time, validText } from './model'
import { ApiError, errorMessage } from './api'

export const methodNames = { card: 'کارت به کارت', gateway: 'درگاه بزن به کارت', manual: 'شارژ دستی' }
export type Method = keyof typeof methodNames
export const stateNames = {
  open: 'در انتظار پرداخت', review: 'در انتظار بررسی', sending: 'در حال ارسال',
  unknown: 'نتیجه نامشخص', settled: 'تایید شده', rejected: 'رد شده', expired: 'منقضی شده',
}
export type DepositState = keyof typeof stateNames
export interface Customer {
  trial: boolean
  user_id: number
  created_at: string
  verified_at: string | null
  full_at: string | null
  phone_suffix: string | null
  balance: number
  remaining: number
}
export interface Deposit {
  id: string
  user_id: number
  level: 0 | 1 | 2
  method: Method
  amount: number
  state: DepositState
  created_at: string
  revision: number
  has_receipt: boolean
  received_at: string | null
  issue: boolean
  reason: string
  issue_reason: string
  sandbox: boolean
  gateway_status: string | null
  expected_rial: number | null
  received_rial: number | null
  related_id?: string | null
  history?: {
    actor_id: number | null
    created_at: string
    event: string
    reason: string
    related_id: string | null
    bank_amount: number | null
  }[] | null
}
export const gatewayLabels = {
  requires_payment: 'در انتظار پرداخت', processing: 'در حال بررسی', partially_paid: 'پرداخت ناقص',
  requires_review: 'نیاز به بررسی', succeeded: 'تایید شده', canceled: 'لغو شده', expired: 'منقضی شده',
  overpaid: 'اضافه‌واریز', late: 'واریز دیرهنگام', duplicate_transfer: 'انتقال تکراری', mismatch: 'مغایرت',
  unknown: 'در حال بررسی',
}
export function gatewayStatus(record: Pick<Deposit, 'gateway_status' | 'state' | 'sandbox' | 'issue'>) {
  const code = record.gateway_status
  const label = code && Object.hasOwn(gatewayLabels, code)
    ? gatewayLabels[code as keyof typeof gatewayLabels] : gatewayLabels.unknown
  const status = (style: string, hint: string) => ({ label, style, hint })
  switch (code) {
    case 'partially_paid': return status('review', 'هنوز مبلغ کامل دریافت نشده است.')
    case 'overpaid': return status('rejected', 'نیاز به بررسی درگاه')
    case 'late': return status('review', 'پس از بسته شدن پرداخت')
    case 'mismatch': return status('rejected', 'مبلغ یا مشخصات پرداخت تطبیق ندارد.')
    case 'duplicate_transfer': return status('rejected', 'این انتقال برای واریز دیگری ثبت شده است.')
    case 'requires_review': return status('review', 'نیاز به بررسی درگاه')
    case 'expired':
    case 'canceled': return status('unknown', record.state === 'settled' ? 'نیاز به بررسی' : 'بدون ثبت اعتبار')
    case 'succeeded':
      if (record.state === 'settled' && !record.issue)
        return status('settled', record.sandbox ? 'ثبت اعتبار آزمایشی' : 'اعتبار ثبت شد')
      return { label: gatewayLabels.requires_review, style: 'review', hint: 'وضعیت ثبت اعتبار را بررسی کنید.' }
    case 'requires_payment': return status('open', '')
    default: return status('unknown', 'منتظر پاسخ درگاه')
  }
}
export const rial = (amount: number | null) => amount == null ? 'نامعلوم' : amount.toLocaleString('fa-IR') + ' ریال'
const depositLabels: Record<string, string> = {
  received: 'دریافت رسید', receipt: 'تصویر رسید دریافت شد.', late: 'دریافت رسید پس از بسته شدن درخواست',
  late_payment: 'کاربر پس از بسته شدن درخواست رسید فرستاده است.', claim: 'درخواست پیگیری کاربر',
  payment_followup: 'کاربر پیگیری واریز را درخواست کرده است.', issue: 'ثبت مغایرت', resolved: 'رفع مغایرت',
  duplicate: 'شناسه بانکی تکراری', duplicate_transfer: 'شناسه بانکی برای واریز دیگری ثبت شده است.',
  mismatch: 'مغایرت مبلغ', amount_mismatch: 'مبلغ واریزی با مبلغ درخواست برابر نیست.',
  rejected: 'رد رسید', settled: 'تایید واریز', customer_cancelled: 'کاربر درخواست را لغو کرد.',
  gateway: 'پاسخ درگاه پرداخت', gateway_verified: 'واریز در درگاه تایید شد.',
}
export const depositEvent = (code: string) => Object.hasOwn(depositLabels, code) ? depositLabels[code] : 'بررسی واریز'
export const depositReason = (value: string) => Object.hasOwn(depositLabels, value) ? depositLabels[value] : value
export interface CreditInfo {
  sales_revision: number
  customer: Customer
  minimum: number | null
  maximum: number | null
  enabled: boolean
}
export interface Journal {
  id: number
  deposit_id: string
  user_id: number
  amount: number
  balance_after: number
  method: Method
  at: string
}
export interface Reconciliation {
  user_id: number
  balance: number
  journal_total: number
  settled_total: number
  matches: boolean
}
export interface Page<T> { items: T[]; total: number }
export interface FinancialSummary {
  summary?: { review: number; unknown: number; credited_today: number }
}

export interface KycPolicy {
  draft_hours: number
  pending_days: number
  correction_days: number
  rejected_days: number
  approved_hours: number
  checks: string[]
}
export const periods = {
  draft_hours: 'پیش‌نویس از آخرین تغییر · ساعت', pending_days: 'انتظار بررسی · روز',
  correction_days: 'فرصت اصلاح · روز', rejected_days: 'حذف بعد از رد · روز',
  approved_hours: 'حذف بعد از تایید · ساعت',
}
export function kycIssue(kyc: KycPolicy) {
  for (const key of Object.keys(periods) as (keyof typeof periods)[]) {
    const n = kyc[key]
    if (!Number.isInteger(n) || n < 1 || n > (key.endsWith('_hours') ? 168 : 30))
      return 'ساعت را بین ۱ تا ۱۶۸ و روز را بین ۱ تا ۳۰ وارد کنید.'
  }
  const texts = kyc.checks
  if (!texts.length || texts.length > 8 || new Set(texts).size !== texts.length)
    return 'بین ۱ تا ۸ معیار متفاوت بنویسید.'
  if (texts.some(t => !validText(t) || t.trim() !== t || /[\u2028\u2029]/.test(t) || [...t].length > 160))
    return 'هر معیار باید در یک خط و بدون فاصله در ابتدا و انتها، بین ۱ تا ۱۶۰ نویسه باشد.'
  return ''
}

export interface Rules {
  kyc?: KycPolicy
  channels: { title: string; url: string; chat_id: number; active: boolean }[]
  support: string | null
  sms: {
    ttl_seconds: number
    resend_seconds: number
    max_attempts: number
    hourly_limit: number
    template_id: number | null
    parameter: string
  }
  phone_limit: number
  full_limit: number
  day_start_minutes: number
  minimum: number | null
  maximum: number | null
  methods: Method[]
  notify_reviewers: boolean
}
export interface Policy { revision: number; rules: Rules }
export interface RuleChange {
  revision: number; actor_id: number; at: string; reason: string
  previous: Audited; current_value: Audited
}
type Audited = Omit<Rules, 'channels' | 'support'> & {
  channels: Pick<Rules['channels'][number], 'title' | 'active'>[]
  support: boolean
}
export const money = (value: number | null) => value === null ? 'تعیین نشده' : value.toLocaleString('fa-IR') + ' تومان'
export const stamp = (value: string) => date(new Date(value)) + '، ' + time(new Date(value))
export const level = (user: Customer) => user.trial ? 'سطح اول آزمایشی' : user.full_at ? 'احراز کامل' : user.verified_at ? 'تایید شماره' : 'تایید نشده'
export const latin = (v: string) => v.trim().replace(/[۰-۹]/g, c => String('۰۱۲۳۴۵۶۷۸۹'.indexOf(c)))
  .replace(/[٠-٩]/g, c => String('٠١٢٣٤٥٦٧٨٩'.indexOf(c)))
export const validTransfer = (v: string) => /^[A-Za-z0-9]{6,96}$/.test(latin(v))
export const validUser = (v: string) => /^[1-9][0-9]*$/.test(latin(v)) && Number(latin(v)) < 2 ** 52
export const validQuery = (v: string) => validUser(v) ||
  /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(latin(v))
export function amount(v: string): number | null {
  const s = latin(v)
  if (!s) return null
  if (!/^(?:[0-9]+|[0-9]{1,3}(?:[,٬][0-9]{3})+)$/.test(s)) return NaN
  const n = Number(s.replace(/[,٬]/g, ''))
  return n > 0 && n <= 10 ** 15 ? n : NaN
}
export function uncertain(error: unknown) {
  return !(error instanceof ApiError) || error.status >= 500 || error.status === 408
}
export function operationError(error: unknown) {
  if (uncertain(error)) return 'نتیجه مشخص نیست. پیش از هر اقدام، وضعیت ثبت شده را بررسی کنید.'
  if (error instanceof ApiError && error.status === 409 && !error.code)
    return 'وضعیت درخواست تغییر کرده است. آخرین اطلاعات را بررسی کنید.'
  return errorMessage(error)
}
export const startTime = (minutes: number) => [Math.floor(minutes / 60), minutes % 60]
  .map(part => String(part).padStart(2, '0')).join(':')
const telegram = /^https:\/\/t\.me\/(?:[A-Za-z][A-Za-z0-9_]{4,31}|\+[A-Za-z0-9_-]{8,100})$/
export function sensitiveRules(old: Rules, next: Rules) {
  const compare = (r: Rules) => ({ ...r, methods: [...r.methods].sort(), support: null, notify_reviewers: false })
  return JSON.stringify(compare(old)) !== JSON.stringify(compare(next))
}
export function rulesIssue(r: Rules): string {
  if (r.kyc) {
    const issue = kycIssue(r.kyc)
    if (issue) return issue
  }
  if (r.channels.some(c => !Number.isSafeInteger(c.chat_id) || c.chat_id >= 0 || c.chat_id <= -(2 ** 52)
    || !validText(c.title) || !telegram.test(c.url))) return 'عنوان، شناسه عددی منفی و لینک عضویت معتبر وارد کنید.'
  if (new Set(r.channels.map(c => c.chat_id)).size !== r.channels.length) return 'شناسه کانال تکراری است.'
  if (r.support && !telegram.test(r.support)) return 'لینک تلگرام پشتیبانی معتبر نیست.'
  if ([r.phone_limit, r.full_limit, r.minimum, r.maximum].some(v => v !== null &&
    (!Number.isSafeInteger(v) || v < 1 || v > 10 ** 15))) return 'مبلغ را به تومان و با عدد صحیح مثبت وارد کنید.'
  if (r.minimum && r.maximum && r.minimum > r.maximum) return 'حداقل شارژ نباید بیشتر از حداکثر باشد.'
  if (r.methods.length && !(r.minimum && r.maximum))
    return 'برای فعال کردن شارژ، حداقل و حداکثر را تعیین کنید.'
  return ''
}

export function summarize(r: Audited | Rules): Record<string, string> {
  const yn = (on: boolean) => on ? 'فعال' : 'غیرفعال'
  const verification: Record<string, string> = {}
  if (r.kyc) {
    for (const key of Object.keys(periods) as (keyof typeof periods)[])
      verification[periods[key]] = digits(r.kyc[key])
    r.kyc.checks.forEach((text, i) => { verification['معیار ' + digits(i + 1)] = text })
  }
  return {
    ...verification,
    'کانال‌ها': r.channels.map(c => c.title + ' · ' + yn(c.active)).join('، ') || 'بدون کانال',
    'تایید شماره': money(r.phone_limit), 'احراز کامل': money(r.full_limit),
    'شروع روز': startTime(r.day_start_minutes),
    'اعتبار کد': r.sms.ttl_seconds + ' ثانیه', 'فاصله ارسال': r.sms.resend_seconds + ' ثانیه',
    'تعداد تلاش': String(r.sms.max_attempts), 'ارسال در ساعت': String(r.sms.hourly_limit),
    'شناسه قالب': String(r.sms.template_id ?? 'تعیین نشده'), 'نام پارامتر': r.sms.parameter,
    'پشتیبانی': yn(!!r.support), 'روش‌های شارژ': r.methods.map(m => methodNames[m]).join('، ') || 'غیرفعال',
    'حداقل شارژ': money(r.minimum), 'حداکثر شارژ': money(r.maximum),
    'اعلان مدیران مجاز': yn(r.notify_reviewers),
  }
}
export function diff(old: Audited | Rules, next: Audited | Rules) {
  const before = summarize(old), after = summarize(next)
  return Object.keys({ ...before, ...after }).filter(k => before[k] !== after[k])
    .map(k => ({ name: k, before: before[k] ?? 'نداشت', after: after[k] ?? 'حذف شد' }))
}
