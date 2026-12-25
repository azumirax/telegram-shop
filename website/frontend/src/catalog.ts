export type Product = 'stars' | 'premium'
export type Draft = {
  product: Product
  amount: number
  recipient: string
  gift: boolean
  price: number
  quotedAt: number
}

export const packages = [
  50, 75, 100, 150, 250, 350, 500, 750, 1000, 1500, 2500, 5000,
  10000, 25000, 35000, 50000, 100000, 150000, 500000, 1000000, 5000000, 10000000,
]
export const periods = [3, 6, 12]
export const labels = { stars: 'استارز تلگرام', premium: 'تلگرام پرمیوم' }
const persian = new Intl.NumberFormat('fa-IR')
export function fa(value: number): string {
  return persian.format(value)
}
export function normalize(value: string): string {
  return value.replace(/[۰-۹٠-٩]/g, digit => String(digit.charCodeAt(0) % 16))
}
export function parseQuantity(value: string): number | null {
  const digits = normalize(value.trim())
  if (!/^[0-9]+$/.test(digits)) return null
  const count = Number(digits)
  return count >= packages[0] && count <= packages.at(-1)! ? count : null
}
export function parseRecipient(value: string): string | null {
  const username = value.trim().replace(/^@/, '')
  return /^[a-zA-Z][a-zA-Z0-9_]{3,30}[a-zA-Z0-9]$/.test(username) ? username : null
}

// مبالغ نمایشی نهایی به تومان از مثال سند قیمت. هیچ نرخی از شبکه خوانده نمی‌شود.
const samplePremium = /* @__PURE__ */ new Map([[3, 2469940], [6, 3293940], [12, 5971940]])
export function priceFor(product: Product, amount: number): number {
  if (product === 'stars' && parseQuantity(String(amount)) === amount) return amount * 3090
  if (product === 'premium' && samplePremium.has(amount)) return samplePremium.get(amount)!
  throw new RangeError('گزینه خرید معتبر نیست.')
}
