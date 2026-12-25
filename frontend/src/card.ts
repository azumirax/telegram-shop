import { latin } from './business'
import { lengthOf, validText } from './model'

interface Destination {
  revision: number
  masked_number: string
  masked_holder: string
  minimum: number | null
  maximum: number | null
  enabled: boolean
}
export interface CardSettings extends Destination {
  rules_revision: number
  configured: boolean
  ready: boolean
  history: (Destination & { at: string; reason: string })[]
}

export const cardDigits = (value: string) => latin(value).replace(/[\s-]/g, '')

export function cardError(number: string, holder: string, reason: string): string {
  if (/[0-9]{12,}/.test(cardDigits(reason)) || (holder.length >= 2 && reason.includes(holder)))
    return 'شماره کارت یا نام دارنده را در دلیل تغییر ننویسید.'
  if (!number && !holder) return ''
  if (!number || !holder) return 'شماره و نام کامل دارنده کارت را با هم وارد کنید.'
  if (!validText(holder) || !/\p{L}/u.test(holder) || lengthOf(holder) < 2 || lengthOf(holder) > 100 || /[\p{N}<>]/u.test(holder))
    return 'نام کامل دارنده کارت را بدون عدد وارد کنید.'
  const invalid = 'شماره ۱۶ رقمی کارت را بررسی کنید.'
  if (!/^\d{16}$/.test(number) || /^(\d)\1+$/.test(number)) return invalid
  const checksum = [...number].reduce((sum, digit, i) => {
    const weight = Number(digit) * (i % 2 ? 1 : 2)
    return sum + (weight > 9 ? weight - 9 : weight)
  }, 0)
  return checksum % 10 ? invalid : ''
}
