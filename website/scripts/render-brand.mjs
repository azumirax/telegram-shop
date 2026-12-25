import { createRequire } from 'node:module'
import { readFileSync, writeFileSync, existsSync } from 'node:fs'
import { join } from 'node:path'

const { chromium } = createRequire(new URL('../frontend/package.json', import.meta.url))('playwright')
const base = process.argv[2]
const read = (path,format) => readFileSync(path).toString(format)
const data = (path,type) => 'data:' + type + ';base64,' + read(path, 'base64')
const logo = name => data(join(base, name+'.svg'), 'image/svg+xml')
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH || (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : undefined),
})
const page = await browser.newPage()
async function render(file,w,h,body) {
  await page.setViewportSize({width:w,height:h})
  await page.setContent(`<!doctype html><html lang="fa" dir="rtl"><style>
    @font-face{font-family:V;src:url(${data('node_modules/@fontsource-variable/estedad/files/estedad-arabic-wght-normal.woff2','font/woff2')});font-weight:100 900}
    *{box-sizing:border-box}body{margin:0;font-family:V,Arial,sans-serif;color:#1b1b38}img{display:block}
    section{display:flex;align-items:center;justify-content:space-between}
    </style>${body}</html>`,{waitUntil:'load'})
  await page.evaluate(async()=>{await document.fonts.ready;await Promise.all(Array.from(document.images,img=>img.decode()))})
  await page.screenshot({path:join(base,file+'.png'),omitBackground:true})
}
for (const [name,width,height] of [['Starino-light',1192,384], ['Starino-dark',1192,384], ['mark',512,512], ['profile',512,512]]) {
  await render(name,width,height,`<img width="${width}" height="${height}" src="${logo(name)}">`)
}
await render('favicon',32,32,`<img width="32" src="${logo('mark')}">`)
await render('share',1200,630,`<section style="height:630px;background:#f2f0ff;padding:60px">
<div><img width="235" src="${logo('Starino-light')}">
<h1 style="font-size:54px;font-weight:900;line-height:1.6;margin:32px 0">خرید استارز و پرمیوم<br>تلگرام با <span style="color:#6445e9">استارینو</span></h1>
<bdi style="font:bold 25px Arial;color:#6445e9">starino.top</bdi></div>
<img width="580" src="${data('src/assets/hero.webp','image/webp')}"></section>`)
await render('identity',1200,820,`<div style="background:#f3f4fb;padding:48px;height:820px">
<section style="margin-bottom:28px"><b style="font-size:32px">هویت بصری استارینو</b><bdi style="font:bold 22px Arial;color:#62637c">Starino · 02</bdi></section>
<section style="overflow:hidden;border-radius:24px">
${['light','dark'].map((name,i)=>'<div style="display:grid;place-items:center;width:50%;height:280px;background:'+(i?'#1b1b38':'#fff')+'"><img width="335" src="'+logo('Starino-'+name)+'"></div>').join('')}
</section>
<section style="border-radius:24px;background:white;margin-top:24px;padding:30px 40px">
<img width="116" src="${logo('profile')}"><img width="64" src="${logo('mark')}"><img width="32" src="${logo('mark')}"><img width="16" src="${logo('mark')}"><div><b style="font-size:27px">استعداد</b><div style="font-size:20px">قیمت ۱۰۰ استارز · ۳۰۹٬۰۰۰ تومان</div></div></section>
<section dir="ltr" style="margin-top:24px">${['#1B1B38','#6445E9','#F1EEFF','#FFC846','#FFFFFF'].map((color,i)=>'<div style="width:19%;padding:40px 0;border-radius:18px;font:bold 20px Arial;text-align:center;background:'+color+';color:'+(i<2?'white':'#1b1b38')+'">'+color+'</div>').join('')}</section></div>`)
writeFileSync(join(base,'Vazirmatn-LICENSE.txt'),readFileSync('node_modules/@fontsource-variable/vazirmatn/LICENSE'))
writeFileSync(join(base,'Estedad-LICENSE.txt'),readFileSync('node_modules/@fontsource-variable/estedad/LICENSE'))
await browser.close()
