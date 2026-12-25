import type { Rules } from './business'

export type ProviderName = 'sms' | 'gateway'
export interface Template { id: number; parameters: string[] }
export interface Gateway {
  merchant: string
  environment: 'sandbox' | 'live'
  callback_url: string
  return_url: string
}
export interface ProviderState {
  name: ProviderName
  revision: number
  enabled: boolean
  configured: boolean
  available: boolean
  healthy: boolean
  can_enable: boolean
  sms: Rules['sms'] | null
  gateway: Gateway | null
  last_test_at: string | null
  last_test_result: string | null
  last_operation_at: string | null
  last_operation_result: string | null
  last_error: string | null
  history: { at: string; revision: number; reason: string; key_changed: boolean; enabled: boolean; test_result: string | null }[]
  templates: Template[]
  suggestion: Template | null
}

const messages: Record<string, string> = {
  sent: 'ارسال توسط سرویس پذیرفته شد.', ok: 'موفق', key_missing: 'کلید ثبت نشده است.', template_missing: 'قالب پیامک را انتخاب کنید.',
  template_pending: 'قالب در انتظار تایید است.', template_rejected: 'قالب رد شده است.',
  template_invalid: 'شناسه قالب و نام پارامتر را بررسی کنید.', unauthenticated: 'کلید پذیرفته نشد.',
  forbidden: 'مجوز اتصال کافی نیست.', rate_limited: 'تعداد درخواست‌ها بیش از حد مجاز است.',
  invalid_response: 'پاسخ سرویس معتبر نیست.', unknown: 'نتیجه نامشخص است.',
  contract_pending: 'میزبان درگاه تایید نشده است.', unavailable: 'اتصال به سرویس در دسترس نیست.',
  rejected: 'سرویس درخواست را نپذیرفت.', validation_error: 'تنظیمات را بررسی کنید.',
  not_found: 'موردی پیدا نشد.', disabled: 'سرویس خاموش است.',
}
export function resultLabel(code: string | null) {
  return !code ? 'انجام نشده' : Object.hasOwn(messages, code) ? messages[code] : 'نتیجه نامشخص است.'
}
export function validDestination(value: string, origin: string) {
  if (!value) return true
  if (!origin.startsWith('https://') || !value.startsWith(origin + '/') || value.length > 2048) return false
  const path = value.slice(origin.length)
  return /^\/[a-zA-Z0-9/_.-]+$/.test(path) && !path.includes('..') && !path.includes('//')
}
