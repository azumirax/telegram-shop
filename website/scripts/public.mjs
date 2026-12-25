// Only approved public text. No customer state, test prices or private routes.
import { writeFileSync } from 'node:fs'
import { infoPages } from '../frontend/src/info.ts'

const pages = {
  '': { title: 'خرید استارز و پرمیوم تلگرام', intro: 'برای خودتان یا هدیه به دیگران، فقط با نام کاربری تلگرام.' },
  services: { title: 'خدمات استارینو', intro: 'استارز و اشتراک پرمیوم تلگرام برای خودتان یا هدیه به دیگران. گیفت، بوست و ری‌اکشن استارزی به‌زودی.' },
  prices: { title: 'قیمت محصولات', intro: 'قیمت بسته‌های استارز و دوره‌های پرمیوم تلگرام را پیش از ورود به تومان ببینید.' },
  stars: { title: 'خرید استارز تلگرام', intro: 'تعداد دلخواه یا یکی از بسته‌های استارز را انتخاب کنید و قیمت آن را به تومان ببینید.' },
  premium: { title: 'خرید تلگرام پرمیوم', intro: 'دوره‌های ۳، ۶ و ۱۲ ماهه را برای خرید یا هدیه اشتراک تلگرام پرمیوم مقایسه کنید.' },
  ...infoPages,
}
writeFileSync('dist/pages.json',JSON.stringify(pages))
