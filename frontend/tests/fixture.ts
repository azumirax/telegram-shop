import { permissions, type Appearance, type MenuButton, type Session } from '../src/model'

function button(title: string, emoji: string, row: number, position: number, primary = false): MenuButton {
  return { title, emoji, row, position, color: primary ? 'primary' : 'default', group: 'main',
    custom_emoji_id: '', visible: true }
}
const welcome = 'سلام {first_name}، به فروشگاه {shop_name} خوش اومدی!\nیکی از گزینه‌های پایین رو انتخاب کن.'
export const appearance: Appearance = {
  buttons: {
    guide: button('راهنمای فروشگاه', '🧭', 4, 2, true),
    services: button('خدمات فروشگاه', '🛍️', 1, 1, true),
    account: button('حساب کاربری', '👤', 2, 1, true),
    topup: button('افزایش موجودی', '💳', 2, 2, true),
    orders: button('سفارش‌های من', '📦', 3, 1),
    support: button('پشتیبانی', '🎧', 3, 2),
    invite: button('دعوت دوستان', '👥', 4, 1),
    hidden: { ...button('مخفی', '🥝', 5, 1), visible: false },
    admin: { ...button('خصوصی', '🥝', 6, 1), group: 'admin' },
  },
  messages: { welcome: { plain: welcome, html: '<b>' + welcome + '</b>' } },
}

export function owner(): Session {
  return {
    csrf: 'test-only', name: 'نیما', role: 'owner', permissions: [...permissions, 'access.manage'],
    revision: 7, shop_name: 'هما', default_shop_name: 'هما',
    manager: { name: 'مینا', grants: ['appearance.manage'] }, appearance,
    bot_url: 'https://t.me/example_bot?start=appearance',
  }
}
