import type { Product } from './catalog'

const defaults = {
  brand: 'استارینو',
  hero: 'برای خودتان یا هدیه به دیگران، فقط با نام کاربری تلگرام.',
  stars: 'برای خرید محتوای دیجیتال و حمایت از سازندگان در تلگرام.',
  premium: 'با پرمیوم، فایل‌های بزرگ‌تر بفرستید، صدا را به متن تبدیل کنید و از امکانات بیشتر چت استفاده کنید.',
  channel: 'Stariino',
  support: 'Starino_Ad',
  first: 'stars' as Product,
  gift: 'هدیه‌های دیجیتال برای دوستانتان',
  boost: 'ارتقای سطح کانال یا گروه',
  reaction: 'حمایت از محتوای دلخواهتان',
}

export type Display = typeof defaults
export const display = {
  ...defaults,
  get channelUrl(): string { return 'https://t.me/' + this.channel },
  get supportUrl(): string { return 'https://t.me/' + this.support },
}

// Apply catalog values before mounting. Only Telegram usernames can affect links.
export function applyDisplay(values?: Partial<Display>) {
  if (!values) return
  const handle = /^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$/
  for (const key of ['channel', 'support'] as const) {
    const value = values[key]
    if (typeof value === 'string' && handle.test(value)) display[key] = value
  }
  if (values.first === 'stars' || values.first === 'premium') display.first = values.first
  for (const key of ['brand', 'hero', 'stars', 'premium', 'gift', 'boost', 'reaction'] as const) {
    const value = values[key]
    if (typeof value === 'string' && value.trim() && !/(?:\/\/|www\.|\bt\.me\/|[a-z]+:)/i.test(value)) {
      display[key] = value.trim()
    }
  }
}
