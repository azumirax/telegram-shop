import { gatewayLabels, type Rules } from './business'

export type ProviderName = 'sms' | 'gateway'
export interface Template { id: number; parameters: string[] }
export type Environment = 'sandbox' | 'production'
export const environmentName = (mode: Environment) => mode === 'production' ? 'عملیاتی' : 'آزمایشی'
export interface Gateway {
  merchant: string
  environment: Environment
  callback_url: string
  return_url: string
}
export interface ProviderState {
  name: ProviderName
  revision: number
  config_revision: number
  selected_environment: Environment | null
  limits_ready: boolean
  encryption_ready: boolean
  production_allowed: boolean
  enabled: boolean
  configured: boolean
  available: boolean
  healthy: boolean
  can_enable: boolean
  return_configured: boolean
  webhook_configured: boolean
  connected: boolean
  template_count: number | null
  sms: Rules['sms'] | null
  gateway: Gateway | null
  last_test_at: string | null
  last_test_result: string | null
  last_operation_at: string | null
  last_operation_result: string | null
  last_error: string | null
  history: { environment: Environment | null; at: string; revision: number; reason: string; key_changed: boolean; enabled: boolean; test_result: string | null }[]
  templates: Template[]
  suggestion: Template | null
}

const messages: Record<string, string> = {
  ...gatewayLabels, ambiguous: 'نیاز به بررسی', idempotency_key_reused: 'مغایرت درخواست پرداخت',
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
export function gatewayEndpoints(origin: string) {
  const base = origin + '/payments/bezanbecard/'
  return [
    { label: 'بازگشت مشتری', url: base + 'return' },
    { label: 'وب‌هوک', url: base + 'webhook' },
  ]
}

export type Credential = 'api_key' | 'return_secret' | 'webhook_secret'
export function credentialError(name: ProviderName, field: Credential, value: string, mode: Environment = 'sandbox') {
  if (!value) return ''
  if (!/^[!-~]{1,1024}$/.test(value)) return 'مقدار را بدون فاصله و با نویسه‌های لاتین وارد کنید.'
  if (name === 'sms') return ''
  if (field === 'api_key') {
    if (mode === 'production') return /^sk_(?!test_).+$/.test(value) ? '' : 'کلید مخفی محیط عملیاتی را وارد کنید.'
    if (mode !== 'sandbox' || !/^(?:sk|rk)_test_.+$/.test(value)) return 'فقط کلید مخفی آزمایشی درگاه را وارد کنید.'
  }
  if (field === 'return_secret' && !/^rds_.{1,1018}$/.test(value)) return 'راز بازگشت مشتری معتبر نیست.'
  if (field === 'webhook_secret' && !/^whsec_.+$/.test(value)) return 'راز وب‌هوک معتبر نیست.'
  return ''
}

export function activationHint(state: ProviderState) {
  if (!state.encryption_ready || (state.sms && !state.available)) return 'کلیدهای داخلی سرور آماده نیستند.'
  if (!state.configured) return 'ابتدا کلید را وارد و ذخیره کنید.'
  const result = state.last_test_result
  if (state.sms && state.connected && result !== 'ok') {
    if (result === 'template_rejected') return 'قالب رد شده است. قالب تاییدشده دیگری انتخاب کنید.'
    if (result === 'template_invalid') return 'اتصال برقرار است. شناسه قالب و نام پارامتر را بررسی کنید.'
    if (result === 'template_pending') return 'قالب در انتظار تایید است. پس از تایید، دوباره اتصال را بررسی کنید.'
    return 'اتصال برقرار است. برای فعال‌سازی، یک قالب تاییدشده انتخاب کنید.'
  }
  if (result && !state.connected) {
    if (result === 'unauthenticated' || result === 'forbidden')
      return resultLabel(result) + ' کلید و مجوزهای آن را بررسی کنید.'
    return resultLabel(result) + ' دوباره اتصال را بررسی کنید.'
  }
  if (state.gateway) {
    if (!state.return_configured && !state.webhook_configured) return 'راز بازگشت مشتری و راز وب‌هوک را ثبت کنید.'
    if (!state.return_configured) return 'راز بازگشت مشتری را ثبت کنید.'
    if (!state.webhook_configured) return 'راز وب‌هوک را ثبت کنید.'
    if (!state.limits_ready) return 'بازه شارژ را در «روش‌های شارژ» بررسی کنید. درگاه از ۱٬۰۰۰ تا ۲۰۰٬۰۰۰٬۰۰۰ تومان می‌پذیرد.'
  }
  return 'اتصال نسخه فعلی تنظیمات را بررسی کنید.'
}
