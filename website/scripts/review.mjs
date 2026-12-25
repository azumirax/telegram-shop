import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { join } from 'node:path'
import { infoPages, supportHours } from '../frontend/src/info.ts'
import { status } from '../frontend/src/components/checkout/status.ts'

const out = process.argv[2]
if (!out) throw new Error('مسیر خروجی را مشخص کنید.')
mkdirSync(out, {recursive: true})
const html = readFileSync('dist/index.html', 'utf8')
const fonts = readFileSync('node_modules/@fontsource-variable/estedad/LICENSE', 'utf8')
const font = readFileSync('node_modules/@fontsource-variable/estedad/files/estedad-arabic-wght-normal.woff2').toString('base64')
const header = `<!DOCTYPE html><html dir="rtl" lang="fa"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml;base64,${readFileSync('src/assets/mark.svg').toString('base64')}"><meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">
<!--${fonts}--><style>@font-face{font-family:V;src:url(data:font/woff2;base64,${font});font-weight:100 900}
*{box-sizing:border-box}body{font-family:V,Arial,sans-serif;color:#1b1b38;background:#f3f4fb;margin:0}a{color:#5835ce;text-decoration:none}</style>`
writeFileSync(join(out,'Starino.html'),html)
// Resize the shop in this document. Some file viewers disallow all nested documents.
const previewTools = `
<style id="preview-css">
#preview-tools{display:none;position:sticky;top:0;z-index:10;padding:8px 10px;justify-content:center;align-items:center;gap:6px;flex-wrap:wrap;border-bottom:1px solid #ddddec;background:white}
#preview-tools b{margin-left:18px}
#preview-tools button{border-radius:9px;padding:9px 16px;font-size:14px;line-height:1.55;font-weight:600;color:#4e4a6e;background:#f4f3fb}
#preview-tools button[aria-pressed=true]{background:#6445e9;color:#fff}
#app{margin-inline:auto}
@supports (container-type:inline-size) and (zoom:1) {
  #app{container:shop / inline-size}
  #preview-tools[data-ready]{display:flex}
}
@media(max-width:580px){#preview-tools b{display:none}#preview-tools button{font-size:13px;padding:8px 12px}}
</style>
<nav id="preview-tools" aria-label="اندازه پیش‌نمایش"><b>بازبینی استارینو</b>
<button data-w="0">خودکار</button><button data-w="390">موبایل</button><button data-w="1440">دسکتاپ</button>
</nav>
`

// Only change width queries in the shop stylesheet. Keep the toolbar and
// motion preferences responsive to the browser. Older browsers get auto size.
function enableSizeControls() {
  if (!window.CSS?.supports('container-type:inline-size') || !CSS.supports('zoom:1')) return
  const site = document.getElementById('app')
  const shop = document.querySelector('head style:not(#preview-css)')
  const controls = document.getElementById('preview-tools')
  const buttons = controls.querySelectorAll('button')
  shop.textContent = shop.textContent
    .replace(/@media\s*(?=\((?:min|max)-width:)/g, '@container shop ')
    .replace(/(\d)vw(?=[,;)}\s])/g, '$1cqw')
  let preset = 0
  function fit() {
    const available = document.documentElement.clientWidth
    site.style.width = preset ? preset + 'px' : '100%'
    site.style.zoom = preset ? Math.min(1, available / preset) : 1
    buttons.forEach(b => b.setAttribute('aria-pressed', String(Number(b.dataset.w) === preset)))
  }
  buttons.forEach(b => b.onclick = () => { preset = Number(b.dataset.w); fit() })
  controls.dataset.ready = ''
  window.addEventListener('resize', fit)
  fit()
}
const preview = html
  .replace('<body>', () => '<body>' + previewTools)
  .replace('</body>', () => '<script>(' + enableSizeControls.toString() + ')()</script></body>')
writeFileSync(join(out,'Preview.html'),preview)

const copy = {
  home:{title:'صفحه اصلی و محصولات',intro:'خرید استارز و پرمیوم تلگرام با استارینو',sections:[
    ['معرفی','برای خودتان یا هدیه به دیگران، فقط با نام کاربری تلگرام.'],
    ['خدمات استارینو','خرید استارز · خرید پرمیوم · مشاهده قیمت‌ها · انتخاب و خرید'],
    ['استارز تلگرام','برای خرید محتوای دیجیتال و حمایت از سازندگان در تلگرام.'],
    ['تلگرام پرمیوم','با پرمیوم، فایل‌های بزرگ‌تر بفرستید، صدا را به متن تبدیل کنید و از امکانات بیشتر چت استفاده کنید.'],
    ['به‌زودی','گیفت تلگرام · هدیه‌های دیجیتال برای دوستانتان\nبوست تلگرام · ارتقای سطح کانال یا گروه\nری‌اکشن استارزی · حمایت از محتوای دلخواهتان'],
    ['چطور خرید کنیم؟','محصول را انتخاب کنید — تعداد استارز یا دوره پرمیوم را مشخص کنید و مبلغ نهایی را ببینید.\nنام کاربری را بنویسید — نام کاربری تلگرام خودتان یا گیرنده هدیه را وارد کنید و با شماره موبایل وارد شوید.\nسفارش را پیگیری کنید — پس از بازبینی و ثبت سفارش، رسید را بارگذاری کنید و وضعیت تحویل را در حساب خود ببینید.'],
    ['اطلاعیه','قیمت‌ها نمونه‌اند. در این پیش‌نمایش سفارش و پرداخت واقعی انجام نمی‌شود.'],
    ['پاورقی','فروشگاه مستقل استارز و پرمیوم تلگرام از سال ۲۰۲۴ میلادی\nپشتیبانی · کانال رسمی · فروشگاه · استارینو · شرایط خرید\nپیش‌نمایش خصوصی استارینو · سفارش، پرداخت و پیامک واقعی غیرفعال‌اند.'],
  ]},
  checkout:{title:'انتخاب، ورود و سفارش',intro:'انتخاب محصول ← ورود ← بازبینی ← پرداخت',sections:[
    ['تعداد استارز یا مدت اشتراک','نمایش همه ۲۲ بسته · بسته‌های پرکاربرد · تعداد دلخواه · از ۵۰ تا ۱۰٬۰۰۰٬۰۰۰ استارز\nیک عدد صحیح از ۵۰ تا ۱۰٬۰۰۰٬۰۰۰، بدون جداکننده بنویسید.'],
    ['گیرنده','برای خودم · برای دیگری · نام کاربری تلگرام شما · نام کاربری تلگرام گیرنده · استفاده از نام کاربری نمونه\nفقط قالب نام کاربری بررسی می‌شود. از نام کاربری آزمایشی استفاده کنید.\nبا یک حرف انگلیسی شروع کنید و ۵ تا ۳۲ حرف، عدد یا زیرخط بنویسید. آخرین نویسه نباید زیرخط باشد.'],
    ['انتخاب شما','مبلغ نهایی · خرید استارز · خرید پرمیوم\nقیمت نمونه است. این خرید آزمایشی است و پرداخت واقعی ندارد.'],
    ['ورود یا ثبت‌نام','شماره موبایل برای ورود و پیگیری سفارش‌هاست. فقط با درخواست شما کد صادر می‌شود.\nشماره موبایل · استفاده از شماره نمونه · دریافت کد آزمایشی · بازگشت به کد قبلی\nپیامکی ارسال نمی‌شود. شماره واقعی وارد نکنید.\nشماره موبایل ایران را با ۰۹ یا ‎+۹۸۹ وارد کنید یا شماره نمونه را انتخاب کنید.'],
    ['تأیید شماره موبایل','کد شش‌رقمی شماره [شماره پوشیده] را وارد کنید.\nویرایش شماره · کد تأیید · کد نمونه · درج کد · وارد شد · تأیید و ادامه · دریافت دوباره کد\nکد درست نیست. کد شش‌رقمی نمونه را وارد کنید.\nاین کد دیگر معتبر نیست. کد تازه بگیرید.\nپنج بار کد نادرست وارد شد. کد تازه بگیرید.\nبین دو درخواست کد باید یک دقیقه فاصله باشد.\nبرای این شماره پنج کد درخواست شده است. یک ساعت دیگر دوباره تلاش کنید.'],
    ['تکمیل مشخصات','این اطلاعات را فقط در اولین ورود می‌پرسیم. اینجا از نام ساختگی استفاده کنید.\nنام · نام خانوادگی · تکمیل با نام نمونه · ادامه\nنام و نام خانوادگی را هر کدام با دست‌کم دو حرف وارد کنید.'],
    ['خلاصه سفارش','خرید برای · نام کاربری مقصد · مبلغ نهایی · ویرایش · انصراف از خرید\nفقط قالب نام کاربری بررسی شده است. پیش از ثبت، مقصد را با حساب تلگرام گیرنده تطبیق دهید.\nنام کاربری مقصد و مبلغ را تأیید می‌کنم.\nثبت سفارش آزمایشی'],
    ['تغییر یا انقضای مبلغ','قیمت از [مبلغ قبلی] به [مبلغ تازه] تومان تغییر کرد. مبلغ را دوباره تأیید کنید.\nاعتبار قیمت تمام شد. مبلغ پس از محاسبه دوباره تغییری نکرد. مبلغ را دوباره تأیید کنید.'],
    ['پرداخت و ارسال رسید','پرداخت غیرفعال است. پول واریز نکنید و فقط از تصویر آزمایشی استفاده کنید.\nمبلغ سفارش · کپی · کارت مقصد · صاحب کارت · کپی شماره\nدر خرید کارت‌به‌کارت، مبلغ و مقصد را با سفارش تطبیق می‌دهید و تصویر رسید را همین‌جا می‌فرستید.\nمبلغ به تومان کپی شد.\nکپی خودکار در این مرورگر در دسترس نیست. مبلغ را انتخاب و کپی کنید.'],
    ['رسید پرداخت','انتخاب تصویر آزمایشی · در حال بررسی تصویر… · استفاده از رسید نمونه · حذف و انتخاب دوباره · ثبت رسید آزمایشی · جزئیات سفارش و ادامه در فرصتی دیگر\nتصویر فقط در همین صفحه دیده می‌شود و جایی فرستاده نمی‌شود.\nتصویر JPG یا PNG تا ۵ مگابایت انتخاب کنید.\nفایل تصویر معتبر نیست. نمونه دیگری را امتحان کنید.\nتصویر باز نشد. تصویر دیگری انتخاب کنید.\nرسید خوانا نیست. تصویر واضح‌تری انتخاب کنید. نیازی به واریز دوباره نیست.'],
    ['حساب کاربری','نام · نام خانوادگی · شناسه مشتری · شماره موبایل · وضعیت شماره · تأیید آزمایشی · مشاهده سفارش‌ها · خروج\nاحراز هویت سطح دوم — این بخش در آینده فعال می‌شود. فعلاً مدرکی از شما نمی‌خواهیم.'],
    ['سفارش‌های من','هنوز سفارشی ثبت نکرده‌اید.\nمشاهده خدمات · سفارش تازه · پیش‌نویس · ادامه سفارش · اصلاح رسید · واریز نکردم، لغو سفارش · پشتیبانی تلگرام'],
    ['پیگیری سفارش','کد پیگیری · ثبت سفارش · رسید · پرداخت · تحویل\nشبیه‌سازی نتیجه بررسی — برای دیدن مرحله بعد در این نمونه، یکی از وضعیت‌ها را انتخاب کنید.'],
    ...Object.entries(status).map(([key,label])=>{
      const source=readFileSync('src/components/checkout/Tracking.vue','utf8')
      return [label,source.match(new RegExp("  "+key+": '([^']+)'"))[1]]
    }),
    ['این صفحه پیدا نشد','نشانی را بررسی کنید یا از فهرست خدمات شروع کنید.'],
    ['دریافت اطلاعات ممکن نشد','اتصال خود را بررسی کنید و دوباره به صفحه خدمات بروید.'],
    ['فروشگاه در حال به‌روزرسانی است','لطفاً کمی بعد دوباره سر بزنید. برای پیگیری سفارش با پشتیبانی در تماس باشید.'],
  ]},
  ...infoPages,
}
const contents=Object.entries(copy)
writeFileSync(join(out,'W08.html'),header+`<title>استارینو | متن‌های تأییدشده</title>
<style>body{line-height:2.05;font-size:16px;color:#393a54}main{width:min(850px,94%);margin:32px auto}
section,header{padding:clamp(20px,4vw,42px);border-radius:20px;background:white;margin:18px 0}
h1,h2,h3{line-height:1.65;color:#1b1b38;margin:0 0 8px}h2{font-size:25px;color:#5237bf}
h3{font-size:18px;margin-top:24px}p{white-space:pre-line;margin:0}nav{display:flex;flex-wrap:wrap;gap:8px;margin-top:20px}
nav a,aside{border-radius:10px;background:#f1eeff;padding:7px 14px}aside{margin:18px 0}
a{font-size:14px;font-weight:bold;display:inline-block}section>a{margin-top:20px}
@media print{nav,section>a{display:none}section{break-before:page}h3{break-after:avoid}body{font-size:13px}}</style>
</head><body><main id="top"><header><b dir="ltr">Starino · W08 · v0.2</b>
<h1>متن‌های فارسی فروشگاه استارینو</h1>
<p>متن‌ها و شرایط تأییدشدهٔ مالک · نسخهٔ آزمایشی</p>
<aside>ساعت پاسخ‌گویی — ${supportHours}. بررسی رسید تا ۲ ساعت کاری، تحویل تا ۴ ساعت کاری پس از تأیید پرداخت، پاسخ به درخواست استرداد تا ۲ روز کاری و ثبت بازپرداخت تا ۳ روز کاری پس از پذیرش درخواست. خرید و پرداخت واقعی غیرفعال است.</aside>
<p>پشتیبانی <bdi>@Starino_Ad</bdi> · کانال رسمی <bdi>@Stariino</bdi> · تماس تلفنی در انتظار اتصال امن شماره عمومی</p>
<nav>${contents.map(([id,a])=>'<a href="#'+id+'">'+a.title+'</a>').join('')}</nav></header>
${contents.map(([id,a])=>'<section id="'+id+'"><h2>'+a.title+'</h2><p>'+a.intro+'</p>'+(a.note?'<aside>'+a.note+'</aside>':'')+a.sections.map(([name,body])=>'<h3>'+name+'</h3><p>'+body+'</p>').join('')+'<a href="#top">بازگشت به فهرست</a></section>').join('')}</main></body></html>`)
