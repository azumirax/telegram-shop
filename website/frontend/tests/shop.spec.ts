import { expect, test, type Page, type TestInfo } from '@playwright/test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { infoTitles } from '../src/info'
import { fa, priceFor } from '../src/catalog'

const atlas = readFileSync('src/assets/services.webp').toString('base64')
const folder = process.env.CAPTURE_DIR || '../review'
const errors = new WeakMap<Page, string[]>()
test.beforeEach(async ({ page, baseURL }) => {
  const issues: string[] = []
  errors.set(page, issues)
  page.on('pageerror', e => issues.push(e.message))
  page.on('console', msg => { if (msg.type() === 'error') issues.push(msg.text()) })
  await page.route('**/*', async route => {
    const request = route.request()
    if (request.method() === 'GET' && request.url().startsWith(baseURL+'/') && request.resourceType() === 'document')
      await route.continue()
    else {
      issues.push('unexpected ' + request.resourceType())
      await route.abort()
    }
  })
})
test.afterEach(async ({ page }) => { expect(errors.get(page)).toEqual([]) })

async function inspect(page: Page, info: TestInfo, name: string) {
  await expect(page.locator('main h1')).toBeVisible()
  await page.evaluate(async () => {
    await document.fonts.ready
    window.getSelection()?.removeAllRanges()
    await Promise.all(Array.from(document.images, img => img.decode()))
  })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(page.viewportSize()!.width)
  expect(await page.locator('.art').evaluateAll((items, data) =>
    items.every(item => getComputedStyle(item).backgroundImage.includes(data)), atlas)).toBe(true)
  if (process.env.CAPTURE) {
    await page.screenshot({ path: join(folder,info.project.name,name+'.png'), fullPage: true })
  }
}
test('فروشگاه، مقصد و قیمت، ورود، رسید، پیگیری، پرمیوم و خروج', async ({ page }, info) => {
  const view = (name: string) => inspect(page,info,name)
  const button = (name: string) => page.getByRole('button', {name, exact: true})
  const current = (route: string) => expect(page).toHaveURL(new RegExp('#/' + route + '$'))
  await page.goto('/')
  await expect(page.locator('.catalog .art')).toHaveCount(5)
  await expect(page.locator('.catalog a')).toHaveCount(2)
  await expect(page.getByText('به‌زودی',{ exact: true })).toHaveCount(3)
  await view('01-home')
  expect(await page.evaluate(() => Array.from(document.fonts).some(f => f.family.includes('Estedad') && f.status==='loaded'))).toBe(true)
  if (process.env.CAPTURE) {
    await page.locator('.catalog').screenshot({ path: join(folder, info.project.name,'icons.png') })
  }
  const buy = page.locator('.choices a').first()
  if (info.project.use.hasTouch) await buy.tap()
  else await buy.press('Enter')
  await current('stars')
  await view('02-stars')
  await page.locator('.more').click()
  await expect(page.locator('.options button')).toHaveCount(22)
  await page.locator('.options button').last().click()
  await expect(page.locator('.sum')).toContainText(fa(priceFor('stars',10000000)))
  await page.locator('.more').click()
  await page.locator('#quantity').fill('۴۹')
  await expect(page.locator('#range')).toHaveClass('error')
  await page.locator('#quantity').fill('۱۲۵')
  await expect(page.locator('.sum')).toContainText(fa(386250))
  await button('برای دیگری').click()
  await page.locator('#recipient').fill('@A')
  await button('خرید استارز').click()
  await expect(page.locator('#recipient')).toBeFocused()
  await view('03-recipient-error')
  await button('استفاده از نام کاربری نمونه').click()
  await page.reload()
  await expect(page.locator('#recipient')).toHaveValue('sample_friend')
  await expect(page.locator('.sum')).toContainText(fa(386250))
  await button('خرید استارز').click()
  await current('login')
  await page.locator('.back').click()
  await current('stars')
  await expect(page.locator('#recipient')).toHaveValue('sample_friend')
  await button('خرید استارز').click()
  await current('login')
  await view('04-login')
  await button('دریافت کد آزمایشی').click()
  await expect(page.getByRole('alert')).toBeVisible()
  await button('استفاده از شماره نمونه').click()
  await button('دریافت کد آزمایشی').click()
  await current('otp')
  await page.reload()
  await view('05-otp')
  await page.locator('#code').fill('123')
  await button('تأیید و ادامه').click()
  await expect(page.getByRole('alert')).toContainText('درست نیست')
  await page.locator('.co-sample').click()
  await button('تأیید و ادامه').click()
  await current('profile')
  await button('ادامه').click()
  await expect(page.getByRole('alert')).toBeVisible()
  await button('تکمیل با نام نمونه').click()
  await view('06-profile')
  await button('ادامه').click()
  await current('summary')
  await expect(page.locator('.summary')).toContainText(fa(386250))
  await expect(page.locator('.summary')).toContainText('@sample_friend')
  await page.getByText('ویرایش',{exact:true}).click()
  await current('stars')
  await page.locator('.options button').nth(2).click()
  await button('خرید استارز').click()
  await current('summary')
  await expect(page.locator('.summary')).toContainText(fa(309000))
  await expect(page.locator('.summary .art-stars')).toHaveCount(1)
  await page.getByRole('checkbox').check()
  await view('07-summary')
  await button('ثبت سفارش آزمایشی').dblclick()
  await current('payment')
  await expect(page.locator('.bank .number')).toHaveText('•••• •••• •••• ••••')
  await expect(button('کپی شماره')).toBeDisabled()
  await view('08-payment')
  await page.locator('input[type=file]').setInputFiles({ name:'invalid.png', mimeType:'image/png', buffer:Buffer.from('sample') })
  await expect(page.getByRole('alert')).toBeVisible()
  await button('استفاده از رسید نمونه').click()
  await view('09-sample')
  await button('ثبت رسید آزمایشی').dblclick()
  await current('order')
  await expect(page.locator('.result')).toContainText('در انتظار بررسی')
  await view('10-tracking')
  await page.locator('main summary').click()
  await button('نیازمند اصلاح').click()
  await view('11-correction')
  await page.getByText('اصلاح رسید',{exact:true}).click()
  await page.locator('input[type=file]').setInputFiles({
    name:'demo.png', mimeType:'image/png', buffer: await page.locator('.amount').screenshot(),
  })
  await button('ثبت رسید آزمایشی').click()
  for (const stage of ['پرداخت تأیید شد','در حال انجام','تکمیل شد']) {
    await page.locator('main summary').click()
    await button(stage).click()
    await expect(page.locator('.result')).toContainText(stage)
  }
  await view('12-complete')
  await page.getByRole('link',{name:'سفارش‌های من'}).click()
  await expect(page.locator('.row')).toHaveCount(1)
  await view('13-orders')
  await page.locator('.sections a').first().click()
  await expect(button('احراز هویت سطح دوم')).toBeDisabled()
  await view('14-account')
  await page.locator('footer a[href="#/premium"]').click()
  await current('premium')
  for (const [i,n] of [3,6,12].entries()) {
    await page.locator('.options button').nth(i).click()
    await expect(page.locator('.sum')).toContainText(fa(priceFor('premium',n)))
  }
  await button('استفاده از نام کاربری نمونه').click()
  await view('15-premium')
  await button('خرید پرمیوم').click()
  await current('summary')
  await expect(page.locator('.summary .art-premium')).toHaveCount(1)
  await view('16-premium-summary')
  await page.getByText('انصراف از خرید').click()
  await current('services')
  await page.locator('.login').click()
  await button('خروج').click()
  await current('')
  await expect(page.locator('.hero')).toBeVisible()
  await page.goBack()
  await current('login')
  await expect(page.locator('#mobile')).toBeVisible()
  await expect(button('خروج')).toHaveCount(0)
})
test('مسیر مستقیم، صفحه‌های عمومی، پیوندها و وضعیت‌های ویژه', async ({page},info) => {
  for (const key of ['prices','services',...Object.keys(infoTitles),'maintenance','error','gift','boost','reaction','constructor']) {
    await page.goto('/#/'+key)
    if (key === 'prices') await expect(page.locator('tbody tr')).toHaveCount(25)
    if (key === 'contact') {
      await expect(page.locator('.channels a')).toHaveCount(2)
      await expect(page.locator('.channels a').first()).toHaveAttribute('href','https://t.me/Starino_Ad')
      await expect(page.locator('.channels a').last()).toHaveAttribute('href','https://t.me/Stariino')
    }
    if (key === 'faq') {
      await page.locator('main summary').first().press('Enter')
      await expect(page.locator('main details[open]')).toHaveCount(1)
    }
    if (['gift','boost','reaction','constructor'].includes(key)) {
      await expect(page.locator('h1')).toContainText('پیدا نشد')
      await expect(page.locator('form')).toHaveCount(0)
      if (key !== 'gift') continue
    }
    if (infoTitles[key]) await expect(page.locator('h1')).toHaveText(infoTitles[key])
    await inspect(page,info,key === 'gift' ? '404' : key)
    await expect(page.locator('body')).not.toContainText(/تبدیل ارز|کیف پول|\bTON\b|تتر|ارز دیجیتال/)
  }
  if (info.project.use.hasTouch) {
    await page.locator('.hamburger').tap()
    await page.keyboard.press('Escape')
    await expect(page.locator('.hamburger')).toBeFocused()
    await page.locator('.hamburger').tap()
    await page.locator('.bar nav a').first().tap()
    await expect(page.locator('.catalog')).toBeVisible()
  }
})
