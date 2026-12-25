import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync,readFileSync } from 'node:fs'
import { join } from 'node:path'
import { createRequire } from 'node:module'
import { createInterface } from 'node:readline'
import { setTimeout as pause } from 'node:timers/promises'

const { chromium,expect } = createRequire(new URL('../frontend/package.json',import.meta.url))('@playwright/test')
const browser = await chromium.launch({
  executablePath:process.env.CHROMIUM_PATH || (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : undefined),
})
try {
  for (const width of [390,1440]) await verify(width)
} finally { await browser.close() }

async function verify(width) {
  const port = width === 390 ? 4191 : 4192
  const url = 'http://127.0.0.1:'+port
  const child = spawn('.venv/bin/python',['-m','starino.demo','--port',String(port)],
    {cwd:'../backend',stdio:['ignore','pipe','inherit']})
  let runtime
  const lines = createInterface({input:child.stdout})
  const exit = once(child,'exit')
  const page = await browser.newPage({ viewport: {width,height:width===390?844:960}, hasTouch:width===390, locale:'fa-IR' })
  page.setDefaultTimeout(11000)
  try {
    const [line] = await once(lines,'line',{signal:AbortSignal.timeout(20000)})
    const dir = line.split(' ').at(-1)
    runtime = dir
    const secret = readFileSync(join(dir,'owner'),'utf8')
    for(let i=0;i<80;i++) {
      if((await fetch(url+'/health').catch(()=>null))?.ok) break
      await pause(100)
    }
    const admin = async (path,body,method='POST') => {
      const response=await fetch(url+'/api/manage/'+path,{method:body?method:'GET',headers:{
        Authorization:'Bearer '+secret,'Content-Type':'application/json','X-Starino':'1',Origin:url,
      }, body:JSON.stringify(body)})
      assert.equal(response.status,200)
      return response.json()
    }
    const errors=[]
    page.on('pageerror',e=>errors.push(e.message))
    page.on('request',req=>{ if (!req.url().startsWith(url+'/')) errors.push(req.resourceType()) })
    page.on('response',res=>{if(res.status()>=400) errors.push([new URL(res.url()).pathname,res.status()])})
    const button = name=>page.getByRole('button',{name,exact:true})
    const click = name=>button(name).click()
    const direct = await page.goto(url+'/guide')
    assert.equal(direct.status(),200)
    await expect(page.locator('main h1')).toContainText('راهنمای خرید')
    await expect(page.locator('link[rel=canonical]')).toHaveAttribute('href','https://starino.top/guide')
    await page.addInitScript(() => {
      window.measure = {lcp:0,cls:0}
      new PerformanceObserver(list => {
        for(const entry of list.getEntries()) if(!entry.hadRecentInput) window.measure.cls += entry.value
      }).observe({type:'layout-shift',buffered:true})
      new PerformanceObserver(list => {
        window.measure.lcp = list.getEntries().at(-1).startTime
      }).observe({type:'largest-contentful-paint',buffered:true})
    })
    await page.goto(url)
    await expect(page.locator('.catalog')).toContainText('۱۵۴٬۵۰۰')
    await page.evaluate(()=>document.fonts.ready)
    await pause(500)
    console.log(width,await page.evaluate(()=>({
      ...window.measure,fcp:performance.getEntriesByName('first-contentful-paint')[0]?.startTime,
      bytes:performance.getEntriesByType('navigation')[0].encodedBodySize,
    })))
    await page.locator('.choices a').first().click()
    await page.locator('#quantity').fill('۱۲۵')
    await expect(page.locator('.sum')).toContainText('۳۸۶٬۲۵۰')
    await click('استفاده از نام کاربری نمونه')
    await click('خرید استارز')
    await page.locator('#mobile').waitFor()
    await page.reload()
    await click('استفاده از شماره نمونه')
    await click('دریافت کد آزمایشی')
    await page.locator('.co-sample').click()
    await click('تأیید و ادامه')
    await click('تکمیل با نام نمونه')
    await click('ادامه')
    const summary=page.locator('.summary')
    await expect(summary).toContainText('۳۸۶٬۲۵۰')
    await page.reload()
    await expect(summary).toContainText('@sample_user')
    const {settings}=await admin('pricing')
    await admin('pricing',{version:settings.version,product:'stars',changes:{profit:'0'}},'PUT')
    const confirm=()=>page.getByRole('checkbox').check()
    await confirm()
    await click('ثبت سفارش آزمایشی')
    await expect(summary.getByRole('alert')).toContainText('۳۷۵٬۰۰۰')
    await expect(button('ثبت سفارش آزمایشی')).toBeDisabled()
    assert.equal((await admin('orders')).length,0)
    await confirm()
    await click('ثبت سفارش آزمایشی')
    await expect(page.locator('.amount')).toContainText('۳۷۵٬۰۰۰')
    await page.reload()
    await expect(button('کپی شماره')).toBeDisabled()
    const upload=async()=>{
      await click('استفاده از رسید نمونه')
      await click('ثبت رسید آزمایشی')
      await expect(page.locator('.result')).toContainText('در انتظار بررسی')
      await expect(page.locator('.tracking details')).toHaveCount(0)
    }
    await upload()
    const queue=await admin('orders')
    assert.equal(queue.length,1)
    const endpoint='orders/'+queue[0].id
    const refresh=async(status)=>{
      await click('به‌روزرسانی وضعیت')
      await expect(page.locator('.result')).toContainText(status)
    }
    await admin(endpoint,{expected_stage:'review',stage:'fix',revision:1,reason:'تصویر واضح‌تر لازم است.'})
    await refresh('تصویر واضح‌تر')
    await page.getByText('اصلاح رسید',{exact:true}).click()
    await upload()
    await admin(endpoint,{expected_stage:'review',stage:'paid',amount:375000,revision:2,reference:'sample-bank'})
    await refresh('پرداخت تأیید شد')
    await admin(endpoint,{expected_stage:'paid',stage:'fulfilling'})
    await admin(endpoint,{expected_stage:'fulfilling',stage:'complete',reference:'sample-delivered'})
    await refresh('تکمیل شد')
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width)
    await page.locator('a.login').click()
    await click('خروج')
    await expect(page.locator('a.login')).toContainText('ورود')
    assert.deepEqual(errors,[])
    console.log(width,'OK')
  } catch(e) {
    console.error('page',page.url(),(await page.locator('main [role=alert]').allTextContents()))
    throw e
  } finally {
    child.kill('SIGTERM')
    await exit
    await page.close()
    if (runtime) assert.equal(existsSync(runtime),false, "پوشهٔ آزمایشی باید پس از خروج بسته شود")
  }
}
