export const permissions = ['appearance.manage', 'settings.view', 'settings.edit', 'history.view', 'identity.review', 'receipt.review', 'wallet.credit'] as const
export type Grant = typeof permissions[number]
type Role = 'owner' | 'manager'
type ActivitySection = 'appearance' | 'settings' | 'access'
export type Section = ActivitySection | 'sales' | 'history' | 'finance' | 'customers' | 'identity' | 'credit'

export interface MenuButton {
  title: string
  emoji: string
  custom_emoji_id: string
  color: 'primary' | 'default' | 'success' | 'danger'
  group: string
  row: number
  position: number
  visible: boolean
}

export interface Appearance {
  buttons: Record<string, MenuButton>
  messages: Record<string, { html: string; plain: string }>
}

export interface Session {
  sales_scope?: string | null
  services_trial?: boolean
  sales_admin?: boolean
  csrf: string
  role: Role
  name: string
  permissions: (Grant | 'access.manage')[]
  revision: number
  shop_name: string
  default_shop_name: string
  manager: { name: string; grants: Grant[] } | null
  appearance: Appearance | null
  bot_url: string
}

export interface Entry {
  revision: number
  at: string
  actor: string
  role: Role | 'system'
  source: 'web' | 'telegram' | 'system'
  kind: ActivitySection
  before: string
  after: string
  reason: string
}

export type Change = { reason: string } & ({ shop_name: string } | { grants: Grant[] })

export function availableSections(session: Session) {
  const sections: Section[] = []
  const allowed = session.permissions
  if (allowed.includes('appearance.manage') && session.appearance) sections.push('appearance')
  if (allowed.includes('settings.view')) sections.push('settings')
  if (session.role === 'owner' && allowed.includes('access.manage')) sections.push('access')
  if (allowed.includes('history.view')) sections.push('history')
  if (session.role === 'owner') sections.push('finance', 'customers')
  else {
    if (allowed.includes('identity.review')) sections.push('identity')
    if (allowed.includes('receipt.review')) sections.push('finance')
    else if (allowed.includes('wallet.credit')) sections.push('credit')
  }
  if (session.role === 'owner' && (session.sales_admin ?? session.services_trial)) sections.push('sales')
  return sections
}

export function toggleGrant(current: Grant[], target: Grant) {
  const next = new Set(current)
  if (next.has(target)) {
    next.delete(target)
    if (target === 'settings.view') next.delete('settings.edit')
  } else {
    next.add(target)
    if (target === 'settings.edit') next.add('settings.view')
  }
  return permissions.filter(permission => next.has(permission))
}

export function menuRows(appearance: Appearance) {
  const visible = Object.values(appearance.buttons)
    .filter(button => button.visible && button.group === 'main')
    .sort((a, b) => a.row - b.row || a.position - b.position)
  const rows = new Map<number, MenuButton[]>()
  for (const button of visible) {
    if (!rows.has(button.row)) rows.set(button.row, [])
    rows.get(button.row)!.push(button)
  }
  return Array.from(rows.entries())
}

export function botLink(url: string) {
  return /^https:\/\/t\.me\/[a-zA-Z0-9_]+\?start=appearance$/.test(url) ? url : ''
}

export function sampleMessage(plain: string, name: string) {
  return plain.replace(/\{(shop_name|first_name)\}/g, (_, key) => key === 'shop_name' ? name : 'سارا')
}

export const lengthOf = (value: string) => Array.from(value.trim()).length
export const validText = (text: string) =>
  !/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ud800-\udfff]/u.test(text.trim()) &&
  text.replaceAll('\u200c', '').trim().length > 0
export const validName = (name: string) => validText(name) && lengthOf(name) >= 2 && lengthOf(name) <= 40
export const validReason = (reason: string) => validText(reason) && lengthOf(reason) >= 1 && lengthOf(reason) <= 160
export const digits = (value: number) => value.toLocaleString('fa-IR', { useGrouping: false })
export const shopTitle = (name: string) => name.startsWith('فروشگاه ') ? name : 'فروشگاه ' + name
export const roleNames = { owner: 'مالک', manager: 'مدیر' }

const timeZone = 'Asia/Tehran'
const clock = new Intl.DateTimeFormat('fa-IR', { timeZone, timeStyle: 'short', hour12: false })
const calendar = new Intl.DateTimeFormat('fa-IR', { timeZone, dateStyle: 'long' })
export const time = (date: Date) => clock.format(date)
export const date = (value: Date) => calendar.format(value)
export const today = () => new Date().toLocaleDateString('fa-IR', { timeZone, dateStyle: 'full' })
