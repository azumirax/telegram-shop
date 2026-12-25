// Only approved public text. No customer state, test prices or private routes.
import { readFileSync, writeFileSync } from 'node:fs'
const live = process.argv[2] === 'live'
const { infoPages } = live ? await import('../frontend/src/articles.ts') : await import('../frontend/src/info.ts')

const pages = {
  '': { title: 'خرید استارز و پرمیوم تلگرام', intro: 'برای خودتان یا هدیه به دیگران، فقط با نام کاربری تلگرام.' },
  services: { title: 'خدمات استارینو', intro: 'استارز و اشتراک پرمیوم تلگرام برای خودتان یا هدیه به دیگران. گیفت، بوست و ری‌اکشن استارزی به‌زودی.' },
  prices: { title: 'قیمت محصولات', intro: 'قیمت بسته‌های استارز و دوره‌های پرمیوم تلگرام را پیش از ورود به تومان ببینید.' },
  stars: { title: 'خرید استارز تلگرام', intro: 'تعداد دلخواه یا یکی از بسته‌های استارز را انتخاب کنید و قیمت آن را به تومان ببینید.' },
  premium: { title: 'خرید تلگرام پرمیوم', intro: 'دوره‌های ۳، ۶ و ۱۲ ماهه را برای خرید یا هدیه اشتراک تلگرام پرمیوم مقایسه کنید.' },
  ...(live ? { login: { title: 'ورود یا ثبت‌نام', intro: 'ورود به حساب کاربری استارینو با شماره موبایل ایران.' } } : {}),
  ...infoPages,
}
const data = JSON.stringify(pages)
if (live) {
  const html = readFileSync('dist-live/index.html', 'utf8')
  if (/پیش‌نمایش|آزمایشی|ساختگی|نمونه|starino\.demo|sample_(friend|user)|starino-private/.test(html + data)) {
    throw Error('ساخت نسخه عمومی متوقف شد. محتوای آزمایشی در خروجی پیدا شد.')
  }
  if (!html.includes('فعلاً سامانه احراز هویت شماره تلفن فعال نیست.')) {
    throw Error('پیام غیرفعال بودن ورود در نسخه عمومی پیدا نشد.')
  }
}
writeFileSync((live ? 'dist-live' : 'dist') + '/pages.json', data)
