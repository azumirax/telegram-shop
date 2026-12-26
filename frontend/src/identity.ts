import { latin, validUser } from './business'
import { validReason } from './model'

export const decisions = { approved: 'تایید شده', correction: 'نیاز به اصلاح', rejected: 'رد شده' }
export const states = { pending: 'در انتظار بررسی', ...decisions, expired: 'منقضی شده' }
export const mediaNames = { card: 'کارت بانکی', pledge: 'تعهدنامه و مدرک هویتی', video: 'ویدیوی رضایت' }
export const evidence = { ...mediaNames, pan: 'شماره کارت' }
export const events = { submitted: 'ثبت پرونده', viewed: 'نمایش مدرک', ...decisions, expired: 'پایان مهلت' }
export type MediaKind = keyof typeof mediaNames
export type Decision = keyof typeof decisions
export type DocumentKind = keyof typeof evidence
export interface IdentityCase {
  id: number
  user_id: number
  revision: number
  state: keyof typeof states
  submitted_at: string
  phone_suffix: string
  suffix: string | null
  reason: string
  correction: DocumentKind | null
  expires_at: string
  checks: string[]
  events: { actor_id: number | null; at: string; event: keyof typeof events; kind: DocumentKind | null; reason: string }[]
}
export interface QueueSummary {
  summary: { pending: number; correction: number; approved: number }
  phone_limit: number
  full_limit: number
  policy_revision: number
}
export const validCaseQuery = (value: string) => {
  const q = latin(value)
  return !q || validUser(q) || /^K-[1-9][0-9]{0,18}$/i.test(q)
}
export const validDecisionReason = (reason: string) =>
  validReason(reason) && !/(?:\p{Nd}[ .-]*){5,}|@|https?:\/\//iu.test(reason)
