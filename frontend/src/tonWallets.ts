export const roles = { receive: 'دریافت', sale: 'فروش' }
export type Role = keyof typeof roles
export const reasons = ['ثبت اولین کیف', 'جایگزینی کیف', 'تغییر مسیر دریافت', 'بازگشت به کیف قبلی']
export const states = { open: 'باز', review: 'نیاز به بررسی', settled: 'تسویه شد', expired: 'مهلت تموم شد' }
export interface Wallet {
  id: string
  role: Role
  address: string
  version: string
  checked_at: string | null
  cursor: string
  open: string
  late: string
  error: boolean
}
export interface Wallets {
  network: 'testnet' | 'production'
  revision: string
  receive: Wallet | null
  sale: Wallet | null
  previous: Wallet[]
  blocked: boolean
  reserved: string
  unknown: string
  signer_ready: boolean
  history: { at: string; revision: string; role: Role; previous: string | null; address: string; reason: string }[]
}
export interface Invoices {
  items: { id: string; state: keyof typeof states; nano: string; expires_at: string }[]
  more: boolean
}
export interface Proposal {
  id: string
  role: Role
  address: string
  previous: string | null
  reason: string
  revision: string
  challenge: string
  expires_at: string
  verified: boolean
}

// Reject malformed or private material before sending anything. The server checks
// the checksum, account, wallet version, network, ownership and outstanding holds.
export const trialAddress = (s: string) => /^0Q[A-Za-z0-9_-]{46}$/.test(s)
export function mayChange(data: Wallets, role: Role) {
  return data.network === 'testnet' && !!data.receive && (role === 'receive' ||
    (data.blocked === false && data.reserved === '0' && data.unknown === '0'))
}
export function matches(p: Proposal, data: Wallets, role: Role, address: string, reason: string) {
  return mayChange(data, role) && p.role === role && p.address === address &&
    p.previous === (data[role]?.address ?? null) && p.revision === data.revision && p.reason === reason &&
    !!p.id && !!p.challenge && typeof p.verified === 'boolean' && Number.isFinite(Date.parse(p.expires_at))
}
