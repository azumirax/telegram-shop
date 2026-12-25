import assert from 'node:assert/strict'
import {randomBytes} from 'node:crypto'
import {existsSync} from 'node:fs'
import {createRequire} from 'node:module'
import {fileURLToPath} from 'node:url'

const {chromium,expect}=createRequire(new URL('../frontend/package.json',import.meta.url))('@playwright/test')
const browser=await chromium.launch({
  executablePath:process.env.CHROMIUM_PATH || (existsSync('/usr/bin/chromium')?'/usr/bin/chromium':undefined)
})
const root='http://127.0.0.1:4189'
const here=file=>fileURLToPath(new URL(file,import.meta.url))
const now=Math.floor(Date.now()/1000)
const csp="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src 'self'; connect-src 'self'; img-src 'self' data: blob:; base-uri 'none'; frame-ancestors 'none'"
try {
  for(const width of [1440,390,320]) await verify(width)
} finally { await browser.close() }

async function verify(width) {
  const page=await browser.newPage({locale:'fa-IR',viewport:{width,height:width<500?844:960},isMobile:width<500,hasTouch:width<500})
  page.setDefaultTimeout(5000)
  const owner=randomBytes(32).toString('hex')
  const reviewer=randomBytes(32).toString('hex')
  const errors=[]
  const calls=[]
  const row={id:'S-DEMO-ORDER',user_id:'S-DEMO-USER',stage:'review',receipts:2,created:now,price:154500,product:'stars',amount:50,recipient:'demo_recipient',gift:true}
  const events=[{actor:'customer',stage:'review',created:now,action:'transition',revision:2}]
  const access={enabled:true,version:1}
  const controls={login:{locked:true,enabled:false,version:0},ordering:{locked:true,enabled:false,version:0},reviewer:{enabled:true,version:1}}
  const article={title:'آشنایی با استارینو',intro:'متن نمونه',sections:[['خرید','نمونهٔ متن خرید']]}
  const display={version:3,history:[],settings:{
    brand:'استارینو',hero:'توضیح نمونه',stars:'شرح استارز',premium:'شرح پرمیوم',channel:'demo_channel',
    support:'demo_support',first:'stars',gift:'گیفت',boost:'بوست',reaction:'ری‌اکشن',maintenance:false
  }}
  const defaults={profit:'3',fee:0,rounding:'half_up',enabled:true}
  const settings={version:2,rate:'200000',rate_at:now,source:'manual',automatic:false,interval:300,ttl:600,max_age:900,
    connection:'manual',packages:[50,75,100],minimum:50,maximum:10000000,periods:[3,6,12],reference_date:'2026-12-25',
    products:{stars:{...defaults,base:'0.015',overrides:{}},premium:{...defaults,overrides:{3:{base:'11.99'},6:{base:'15.99'},12:{base:'28.99'}}}}}
  const image=await page.evaluate(()=>document.createElement('canvas').toDataURL('image/jpeg').split(',')[1])
  let outdated=false
  page.on('pageerror',err=>errors.push(err.name))
  page.on('console',message=>{
    if(message.text().includes(owner)||message.text().includes(reviewer)) errors.push('token in console')
    if(/Content Security Policy/i.test(message.text())) errors.push('CSP')
  })
  await page.route('**/*',async route=>{
    const req=route.request()
    const {origin,pathname}=new URL(req.url())
    if(origin!==root || req.url().includes(owner)||req.url().includes(reviewer)){
      errors.push('unexpected destination')
      return route.abort()
    }
    if(pathname==='/') return route.fulfill({path:here('index.html'),headers:{'Content-Security-Policy':csp}})
    if(pathname==='/font.woff2') return route.fulfill({path:here('../frontend/node_modules/@fontsource-variable/vazirmatn/files/vazirmatn-arabic-wght-normal.woff2')})
    const authorization=req.headers().authorization
    const role=authorization==='Bearer '+owner?'owner':authorization==='Bearer '+reviewer?'reviewer':null
    if(!pathname.startsWith('/api/manage/')||req.headers()['x-starino']!=='1'||req.headers().cookie) errors.push('boundary')
    if(!role) return route.fulfill({status:403,json:{error:'denied'}})
    const endpoint=pathname.slice('/api/manage/'.length)
    const body=req.postDataJSON()
    const method=req.method()
    if(role==='reviewer'&&!['me','orders','orders/'+row.id].includes(endpoint)) errors.push('reviewer scope')
    if(method!=='GET') calls.push({endpoint,body,method})
    const respond=json=>route.fulfill({json})
    switch(endpoint){
      case 'me': return respond({role})
      case 'orders': return respond([row])
      case 'orders/'+row.id:
        if(!body) return respond(events)
        row.stage=body.stage
        return respond(row)
      case 'orders/'+row.id+'/notes':
        events.push({actor:role,created:now,action:'note',reason:body.text})
        return respond({saved:true})
      case 'orders/'+row.id+'/receipt':
        return route.fulfill({contentType:'image/jpeg',body:Buffer.from(image,'base64')})
      case 'customers': return respond([{id:row.user_id,created:now,verified:true,orders:1,access}])
      case 'customers/'+row.user_id:
        Object.assign(access,body,{version:access.version+1})
        return respond(access)
      case 'controls': return respond({services:controls,history:[]})
      case 'controls/reviewer':
        Object.assign(controls.reviewer,body,{version:controls.reviewer.version+1})
        return respond(controls.reviewer)
      case 'content': return respond({pages:{about:{version:0,article}},history:[{slug:'about',version:0,actor:'owner',changed:now,data:JSON.stringify(article)}]})
      case 'content/about':
        Object.assign(article,body.article)
        return respond({})
      case 'display':
        if(method==='GET') return respond(display)
        if(body.version!==display.version) return route.fulfill({status:409,json:{error:'outdated',message:'تغییر هم‌زمان'}})
        display.settings=body.settings
        display.history.unshift({actor:role,version:++display.version,changed:now,reason:body.reason})
        return respond({})
      case 'pricing':
        if(!body) return respond({settings,history:[{action:'manual',actor:'owner',at:now,details:{rate:settings.rate},version:settings.version}]})
        if(outdated) return route.fulfill({status:409,json:{error:'outdated',message:'تغییر هم‌زمان'}})
        if(body.version!==settings.version) errors.push('stale version')
        settings.version++
        return respond(settings)
      default:
        errors.push('unexpected endpoint')
        return route.abort()
    }
  })
  const locator=selector=>page.locator(selector)
  const button=text=>page.getByRole('button',{name:text,exact:true})
  const click=text=>button(text).click()
  const check=async()=>{
    await expect(locator('#workspace')).not.toHaveAttribute('aria-busy','true')
    await page.evaluate(()=>document.fonts.ready)
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth),false)
    assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0)
    assert.ok(!(await page.content()).includes(owner))
    assert.ok(!(await page.content()).includes(reviewer))
  }
  const login=async value=>{
    await locator('#token').fill(value)
    await click('ورود به پنل')
    await expect(locator('#token')).toHaveValue('')
  }
  const confirm=async()=>{await click('تأیید نهایی');await check()}
  const navigate=async key=>{await locator('#nav-'+key).click();await check()}
  const last=()=>calls.at(-1)
  try {
    await page.goto(root)
    await login(randomBytes(32).toString('hex'))
    await expect(locator('#login-error')).toContainText('کلید')
    await login(owner)
    await expect(locator('#page-title')).toHaveText('صف سفارش‌ها')
    await check()
    await locator('input[name=query]').fill('demo_recipient')
    await click('اعمال فیلتر')
    await locator('.order button').click()
    await expect(locator('#page-title')).toHaveText('جزئیات سفارش')
    await check()
    await locator('select[name=revision]').selectOption('1')
    await expect(button('بررسی تصمیم')).toBeDisabled()
    await locator('select[name=revision]').selectOption('2')
    await click('نمایش رسید')
    await expect(locator('.viewer img')).toBeVisible()
    await check()
    const unsafe='<img src=x onerror=alert(1)>'
    await locator('textarea[name=text]').fill(unsafe)
    await click('ثبت یادداشت')
    await expect(locator('.events')).toContainText(unsafe)
    await expect(locator('.events img')).toHaveCount(0)
    await locator('select[name=stage]').selectOption('paid')
    await locator('input[name=amount]').fill('۱۵۴۵۰۰')
    await locator('input[name=reference]').fill('DEMO')
    await click('بررسی تصمیم')
    await click('انصراف')
    assert.equal(calls.length,1)
    await click('بررسی تصمیم')
    await confirm()
    assert.deepEqual(last().body,{expected_stage:'review',revision:2,stage:'paid',amount:154500,reference:'DEMO'})
    await click('پروندهٔ کاربر')
    await locator('summary').first().click()
    await locator('textarea[name=reason]').fill('آزمون محدودیت')
    await click('غیرفعال کردن')
    await confirm()
    assert.deepEqual(last().body,{version:1,enabled:false,reason:'آزمون محدودیت'})
    await navigate('controls')
    for(const service of ['login','ordering']) await expect(locator('#service-'+service+' button')).toBeDisabled()
    await locator('#service-reviewer textarea').fill('آزمون نقش')
    await locator('#service-reviewer button').click()
    await confirm()
    assert.equal(last().endpoint,'controls/reviewer')
    controls.login.locked=false
    await locator('#refresh').click()
    await expect(locator('#service-login button')).toBeEnabled()
    await locator('#service-login textarea').fill('آزمون کنترل')
    await locator('#service-login button').click()
    await click('انصراف')
    assert.equal(last().endpoint,'controls/reviewer')
    await navigate('pricing')
    await locator('[name=profit]').fill('۰')
    await click('ذخیرهٔ محصول')
    await confirm()
    assert.equal(last().body.changes.profit,'0')
    assert.equal(last().body.amount,null)
    await locator('[name=product]').selectOption('premium')
    await locator('[name=package]').selectOption('6')
    await locator('[name=fee]').fill('۴۰۰۰')
    await click('ذخیرهٔ محصول')
    await confirm()
    assert.deepEqual(last().body.changes,{base:'15.99',fee:4000,profit:null,enabled:null,rounding:null})
    assert.equal(last().body.amount,6)
    await locator('[name=rate]').fill('۱۲۳۴۵۶٫۲')
    await click('ثبت نرخ دستی')
    await confirm()
    assert.deepEqual(last().body.changes,{rate:'123456.2'})
    await locator('[name=automatic]').selectOption('true')
    await click('ذخیرهٔ چرخه')
    await confirm()
    assert.deepEqual(last().body.changes,{automatic:true,interval:300,ttl:600,max_age:900})
    outdated=true
    await click('ذخیرهٔ بسته‌ها')
    await confirm()
    await expect(locator('#notice')).toHaveText('تغییر هم‌زمان')
    assert.deepEqual(last().body.changes.packages,[50,75,100])
    await navigate('content')
    await click('افزودن بخش')
    await locator('[name=heading]').last().fill('موضوع')
    await locator('[name=body]').last().fill('متن')
    await click('ذخیرهٔ متن')
    await confirm()
    assert.equal(last().body.version,0)
    assert.deepEqual(last().body.article.sections.at(-1),['موضوع','متن'])
    await locator('input[name=title]').fill('پیش‌نویس مقاله')
    await locator('#display > summary').click()
    const field=name=>locator('#display [name='+name+']')
    await expect(field('brand')).toHaveValue('استارینو')
    await check()
    for(const [name,max] of Object.entries({brand:30,hero:200,stars:200,premium:200,gift:120,boost:120,reaction:120,channel:32,support:32}))
      await expect(field(name)).toHaveAttribute('maxlength',String(max))
    await field('support').fill('@example')
    await field('reason').fill('آزمون تنظیمات')
    await click('ذخیرهٔ مشخصات سایت')
    await expect(locator('#notice')).toContainText('بدون @')
    await field('support').fill('sample_support')
    await field('first').selectOption('premium')
    await field('maintenance').selectOption('true')
    const original={...display.settings}
    await click('ذخیرهٔ مشخصات سایت')
    await expect(locator('#confirm-text')).toContainText('صفحهٔ تعمیرات')
    await click('انصراف')
    assert.equal(last().endpoint,'content/about')
    await click('ذخیرهٔ مشخصات سایت')
    await confirm()
    assert.deepEqual(last(),{method:'PUT',endpoint:'display',body:{version:3,reason:'آزمون تنظیمات',
      settings:{...original,first:'premium',support:'sample_support',maintenance:true}}})
    await expect(locator('input[name=title]')).toHaveValue('پیش‌نویس مقاله')
    await locator('#display details summary').click()
    await expect(locator('#display .events')).toContainText('آزمون تنظیمات')
    display.version++
    await field('maintenance').selectOption('false')
    await field('reason').fill('پایان تعمیرات')
    await click('ذخیرهٔ مشخصات سایت')
    await confirm()
    await expect(locator('#notice')).toContainText('تغییر هم‌زمان')
    assert.equal(display.settings.maintenance,true)
    await click('دریافت نسخهٔ تازه')
    await expect(field('maintenance')).toHaveValue('true')
    await field('maintenance').selectOption('false')
    await field('reason').fill('پایان تعمیرات')
    await click('ذخیرهٔ مشخصات سایت')
    await confirm()
    assert.equal(display.settings.maintenance,false)
    await page.reload()
    await expect(locator('#workspace')).toBeHidden()
    row.stage='review'
    await login(reviewer)
    await expect(locator('#page-title')).toHaveText('صف سفارش‌ها')
    await check()
    await locator('.order button').click()
    await expect(locator('#page-title')).toHaveText('جزئیات سفارش')
    await check()
    await expect(locator('nav button')).toHaveCount(1)
    // The queue's filter also uses name=stage. Only inspect the reviewer's decision form.
    const options = locator('form').filter({has:button('بررسی تصمیم')}).locator('select[name=stage] option')
    await expect(options).toHaveCount(3)
    assert.deepEqual(await options.evaluateAll(nodes=>nodes.map(n=>n.value)),['fix','mismatch','rejected'])
    await click('خروج')
    await expect(locator('#workspace')).toBeHidden()
    await expect(locator('#page')).toBeEmpty()
    assert.deepEqual(errors,[])
    console.log('پنل مدیریت، عرض',width,'موفق')
  } finally { await page.close() }
}
