import { test, expect, type Page } from '@playwright/test'
import { owner } from './fixture'
import { id, waiting, complete, report } from './salesFixture'
import type { Change } from '../src/sales'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const open = async (page: Page, path = '') => {
  await page.goto('./#sales' + path)
  await expect(page.locator('.sales fieldset').first()).toBeEnabled()
}
async function fixture(page: Page) {
  const session = { ...owner(), services_trial: true }
  const mock = { session, report: report(), paths: [] as string[], requests: [] as Change[],
    passkey: false, fallback: true, changeStatus: 200, expires: 60, proofs: [] as string[] }
  const nonce = crypto.randomUUID()
  await page.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url())
    if (url.pathname === '/api/session') return route.fulfill({ json: session })
    if (!url.pathname.startsWith('/api/sales')) return route.fulfill({ status: 404 })
    mock.paths.push(req.method() + ' ' + url.pathname + url.search)
    const path = url.pathname.split('/').at(-1)
    if (req.method() === 'POST') {
      expect(req.headers()['x-csrf-token']).toBe(session.csrf)
      const { proof, ...body } = req.postDataJSON()
      if (path === 'challenge') {
        mock.requests.push(body)
        return route.fulfill({ json: { challenge: nonce, expires_in: mock.expires, fallback: mock.fallback,
          publicKey: mock.passkey ? { challenge: btoa(nonce) } : null } })
      } else if (path === 'change') {
        expect(body).toEqual(mock.requests.at(-1))
        expect(proof?.challenge === nonce).toBe(true)
        if (proof.assertion && !proof.password && !proof.code) mock.proofs.push('passkey')
        else if (proof.password && /^\d{6}$/.test(proof.code) && !proof.assertion) mock.proofs.push('fallback')
        if (mock.changeStatus !== 200) return route.fulfill({ status: mock.changeStatus, json: {} })
        if (body.value) mock.report.value = body.value
      } else if (path === 'stop') {
        expect(body).toEqual({})
        mock.report.paused = true
        mock.report.cause = 'manual'
      } else if (path === 'status') {
        expect(body).toEqual({ order_id: id })
      } else throw new Error('Unexpected operation')
    }
    return route.fulfill({ json: mock.report })
  })
  return mock
}

async function fits(page: Page) {
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
}
async function challenge(page: Page) {
  await page.getByLabel('دلیل تغییر').fill('آزمون تغییر فروش')
  await button(page, 'ادامه برای تایید').click()
}
async function backup(page: Page) {
  await page.getByLabel('رمز حساب مالک').fill(crypto.randomUUID())
  await page.getByLabel('کد برنامه احراز هویت').fill(String(Math.floor(100000 + Math.random() * 900000)))
  await button(page, 'تایید با رمز و کد برنامه').click()
}

test('sales deep links request only the chosen order and never replay status on reload', async ({ page }) => {
  const mock = await fixture(page)
  await open(page, '/' + id + '/status')
  await expect(page.getByText('پرداخت ثبت شده و منتظر تایید تحویلیم')).toBeVisible()
  await expect(page).toHaveURL(new RegExp('#sales/' + id + '$'))
  await page.reload()
  await button(page, 'بررسی مجدد وضعیت').click()
  await expect(page.getByText(/وضعیت همین سفارش بررسی شد/)).toBeVisible()
  expect(mock.paths).toEqual(['POST /api/sales/status', 'GET /api/sales?order_id=' + id, 'POST /api/sales/status'])
})

test('sales navigation, pending approval, settled package and cost breakdown fit a narrow screen', async ({ page }) => {
  const mock = await fixture(page)
  await open(page)
  await fits(page)
  await page.setViewportSize({ width: 320, height: 740 })
  const section = page.getByLabel('بخش مدیریت فروش')
  for (const tab of ['overview', 'limits', 'products', 'drift', 'circuit', 'connection', 'history', 'wallet', 'costs', 'follow', 'approvals']) {
    await section.selectOption(tab)
    await fits(page)
  }
  await button(page, 'مشاهده جزئیات سفارش').click()
  await expect(button(page, 'تایید همین سفارش')).toBeEnabled()
  await fits(page)
  await button(page, 'تایید همین سفارش').click()
  await fits(page)
  await challenge(page)
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  expect(mock.requests.at(-1)).toMatchObject({ order_id: waiting, action: 'approve' })
  await fits(page)
  await button(page, 'انصراف').click()
  await button(page, 'رد پیش از ارسال').click()
  await challenge(page)
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  expect(mock.requests.at(-1)).toMatchObject({ order_id: waiting, action: 'reject' })
  expect(mock.proofs).toEqual([])
  await page.goto('about:blank')
  await open(page, '/' + complete)
  await expect(page.getByText(/مدیر کانال باید قرعه‌کشی/)).toBeVisible()
  await expect(page.locator('.sales')).toContainText('۲۰٬۸۲۰ تومان')
  await fits(page)
})

test('a fresh fallback is required and changing limits preserves exact old and new amounts', async ({ page }) => {
  const mock = await fixture(page)
  await open(page)
  await button(page, 'تنظیم سقف‌ها').click()
  await page.getByLabel('سقف پرداخت خودکار').fill('۰٫۹۰۰۰۰۰۰۰۱')
  await button(page, 'مرور تغییرها').click()
  await expect(page.locator('.sales')).toContainText('۱٫۱۱۱۱۱۱۱۱۱')
  await expect(page.locator('.sales')).toContainText('۰٫۹۰۰۰۰۰۰۰۱')
  await challenge(page)
  await button(page, 'تایید با رمز و کد برنامه').click()
  await expect(page.getByRole('alert')).toContainText('کد شش رقمی')
  expect(mock.proofs).toEqual([])
  await backup(page)
  await expect(page.getByText('تغییر آزمایشی ثبت شد.')).toBeVisible()
  expect(mock.requests).toMatchObject([{ revision: '7', confirmed: true, action: 'configure', value: { auto_nano: '900000001' } }])
  expect(mock.proofs).toEqual(['fallback'])
  await expect(page.getByLabel('رمز حساب مالک')).toHaveCount(0)
})

test('passkey requests required user verification, conflict requires refresh and stop stays immediate', async ({ page }) => {
  const mock = await fixture(page)
  mock.passkey = true
  mock.changeStatus = 409
  await page.addInitScript(() => {
    navigator.credentials.get = async options => {
      if (options?.publicKey?.userVerification !== 'required') throw new Error('Missing user verification')
      const result = Object.create(PublicKeyCredential.prototype)
      result.toJSON = () => ({ type: 'public-key' })
      return result
    }
  })
  await open(page)
  await button(page, 'توقف فوری پرداخت‌ها').click()
  await button(page, 'ازسرگیری پرداخت‌ها').click()
  await challenge(page)
  await expect(page.getByLabel('رمز حساب مالک')).toHaveCount(0)
  await button(page, 'تایید با کلید عبور').click()
  await expect(page.getByRole('alert')).toContainText('عوض شده')
  await expect(button(page, 'ادامه برای تایید')).toHaveCount(0)
  expect(mock.requests.at(-1)?.action).toBe('resume')
  expect(mock.proofs).toEqual(['passkey'])
  await button(page, 'گرفتن نسخه تازه').click()
  await button(page, 'ازسرگیری پرداخت‌ها').click()
  await challenge(page)
  await expect(button(page, 'تایید با کلید عبور')).toBeVisible()
  await button(page, 'توقف فوری پرداخت‌ها').click()
  await expect(page.getByText(/پرداخت تازه متوقف شد/)).toBeVisible()
  expect(mock.paths.at(-1)).toBe('POST /api/sales/stop')
  expect(mock.proofs).toEqual(['passkey'])
})

test('expired approval and unknown supply result never auto-submit again', async ({ page }) => {
  const mock = await fixture(page)
  mock.expires = 1
  mock.report.stock.held = '0'
  mock.changeStatus = 503
  await open(page)
  await button(page, 'موجودی کیف خرید').click()
  await page.getByLabel('شناسه یکتای تامین').fill('demo-ton')
  await page.getByLabel('مقدار خالص TON').fill('۳٫۵')
  await page.getByLabel('اصل خرید (تومان)').fill('۳۰۰۰۰۰')
  await button(page, 'مرور تامین').click()
  await challenge(page)
  await expect(page.getByRole('alert')).toContainText('مهلت تایید')
  expect(mock.proofs).toEqual([])
  mock.expires = 60
  await challenge(page)
  await backup(page)
  await expect(page.getByRole('alert')).toContainText('نتیجه تغییر مشخص نیست')
  expect(mock.requests.at(-1)).toMatchObject({ action: 'supply', supply: { method: 'ton', nano: '3500000000' } })
  await button(page, 'گرفتن نسخه تازه').click()
  await expect(button(page, 'مرور تامین')).toBeVisible()
  expect(mock.proofs).toEqual(['fallback'])
})

test('no sales access outside owner trial even on a direct status link', async ({ page }) => {
  const mock = await fixture(page)
  mock.session.role = 'manager'
  mock.session.permissions = []
  await page.goto('./#sales/' + id + '/status')
  await expect(page.locator('aside')).toBeVisible()
  await expect(page.locator('.sales')).toHaveCount(0)
  expect(mock.paths).toEqual([])
})

test('manual stop before configuration can release TON alone after fresh owner approval', async ({ page }) => {
  const mock = await fixture(page)
  Object.assign(mock.report, { revision: '0', paused: true, cause: 'unconfigured' })
  mock.report.value.order_nano = '0'
  await open(page)
  await expect(button(page, 'ازسرگیری پرداخت‌ها')).toBeDisabled()
  await button(page, 'توقف فوری پرداخت‌ها').click()
  await button(page, 'ازسرگیری پرداخت‌ها').click()
  await expect(page.locator('.sales')).toContainText('خرید فرگمنت تا تنظیم محدودیت‌ها بسته می‌مونه')
  await challenge(page)
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  expect(mock.requests.at(-1)?.action).toBe('resume')
  expect(mock.proofs).toEqual([])
})
