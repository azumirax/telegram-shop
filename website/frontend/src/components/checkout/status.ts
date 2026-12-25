import type { Stage } from '../../session'

export const status: Record<Stage, string> = {
  unpaid: 'در انتظار پرداخت',
  upload: 'در انتظار ارسال رسید',
  review: 'در انتظار بررسی',
  mismatch: 'در انتظار بررسی مغایرت',
  fix: 'نیازمند اصلاح',
  rejected: 'رسید رد شد',
  paid: 'پرداخت تأیید شد',
  fulfilling: 'در حال انجام',
  complete: 'تکمیل شد',
  cancelled: 'لغو شد',
  refunded: 'وجه بازگردانده شد',
}
