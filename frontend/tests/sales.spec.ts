import { test, expect, type Page } from '@playwright/test'
import { owner } from './fixture'
import { id, waiting, complete, report } from './salesFixture'
import { applyPatch, keys, policyFields, pricing, products, type Change } from '../src/sales'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const open = async (page: Page, path = '') => {
  await page.goto('./#sales' + path)
  await expect(page.locator('.sales fieldset').first()).toBeEnabled()
}
async function fixture(page: Page) {
  const session = { ...owner(), services_trial: true, sales_scope: crypto.randomUUID() }
  const mock = { session, report: report(), paths: [] as string[], requests: [] as Change[],
    expired: false, dropReply: false, passkey: false, fallback: true, changeStatus: 200, expires: 60, proofs: [] as string[] }
  const nonce = crypto.randomUUID()
  await page.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url())
    if (url.pathname === '/api/session') return route.fulfill(mock.expired ? { status: 401 } : { json: session })
    if (url.pathname === '/api/login') {
      mock.expired = false
      session.csrf = crypto.randomUUID()
      return route.fulfill({ json: session })
    }
    if (url.pathname === '/api/logout') return route.fulfill({ status: 204 })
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
        if (body.value) {
          const report = mock.report
          applyPatch(report.value, body.section, body.value)
          if (!report.completed.includes(body.section)) report.completed.push(body.section)
          report.revision = String(BigInt(report.revision) + 1n)
          report.history.unshift({ ...body, at: report.at!, completed: [...report.completed], paused: report.paused,
            revision: report.revision, value: structuredClone(report.value) })
        }
        if (mock.dropReply) return route.abort()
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

test('stopped market setup labels the real book and prevents resume', async ({ page }) => {
  const mock = await fixture(page)
  Object.assign(mock.report, { trial: false, sales_revision: '22', setup: true, paused: true })
  await open(page)
  await expect(page.getByText(/فقط تنظیمات و سند تأمین واقعی/)).toBeVisible()
  await expect(button(page, 'ازسرگیری پرداخت‌ها')).toHaveCount(0)
  expect(mock.requests).toEqual([])
})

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

test('customer review distinguishes broadcast, report uncertainty and queued rechecks', async ({ page }) => {
  const mock = await fixture(page)
  Object.assign(mock.report.orders[0], { kind: 'stars', recipient: 'customer', winners: null, reason: 'customer_broadcast' })
  await open(page, '/' + id)
  await expect(page.locator('.sales')).toContainText('نتیجه انتقال تون هنوز قطعی نیست')
  mock.report.orders[0].reason = 'customer_report'
  await button(page, 'بررسی مجدد وضعیت').click()
  await expect(page.locator('.sales')).toContainText('پذیرش گزارش فرگمنت در حال بررسیه')
  mock.report.orders[0].reason = 'customer_recheck'
  await button(page, 'بررسی مجدد وضعیت').click()
  await expect(page.locator('.sales')).toContainText('پیگیری دوباره همین سفارش در صفه')
  await page.setViewportSize({ width: 320, height: 740 })
  await fits(page)
})

test('direct order distinguishes commercial completion, historical rate and inventory gain', async ({ page }) => {
  const mock = await fixture(page)
  Object.assign(mock.report.orders[2], {
    kind: 'premium', recipient: 'customer', completion: 'chain_and_accepted', winners: null, revision: '5',
    pricing: { rate_source: 'sandbox', rate_at: '1796978200', rate_toman: '195000.123456789',
      book: '158180', replacement: '157000', cost: '158180' },
    earnings: { sale_profit: '22000', inventory_gain: '-1180' },
  })
  await open(page, '/' + complete)
  await expect(page.getByText(/وصول به حساب گیرنده به‌طور مستقل مشاهده نشده/)).toBeVisible()
  await expect(page.getByText('شناسه فنی تحویل')).toHaveCount(0)
  await expect(page.getByText('شناسه فنی تسویه')).toBeVisible()
  await expect(page.locator('.sales')).toContainText('۱۹۵۰۰۰٫۱۲۳۴۵۶۷۸۹ تومان برای هر TON')
  await expect(page.locator('.sales')).toContainText('۲۲٬۰۰۰ تومان')
  await expect(page.locator('.sales')).toContainText('۱٬۱۸۰ تومان')
  await page.setViewportSize({ width: 320, height: 740 })
  await fits(page)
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
  await expect(page.getByText('شناسه فنی تحویل')).toBeVisible()
  await expect(page.locator('.receipt')).toHaveText(mock.report.orders[2].receipt!)
  await fits(page)
})

test('a fresh fallback is required and changing limits preserves exact old and new amounts', async ({ page }) => {
  const mock = await fixture(page)
  await open(page)
  await button(page, 'تنظیم سقف‌ها').click()
  await page.getByLabel('سقف پرداخت خودکار').fill('۰٫۹۰۰۰۰۰۰۰۱')
  await button(page, 'مرور محدودیت‌ها').click()
  await expect(page.locator('.sales')).toContainText('۱٫۱۱۱۱۱۱۱۱۱')
  await expect(page.locator('.sales')).toContainText('۰٫۹۰۰۰۰۰۰۰۱')
  await challenge(page)
  await button(page, 'تایید با رمز و کد برنامه').click()
  await expect(page.getByRole('alert')).toContainText('کد شش رقمی')
  expect(mock.proofs).toEqual([])
  await backup(page)
  await expect(page.getByText('محدودیت‌ها ذخیره شد.')).toBeVisible()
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
  Object.assign(mock.report, { revision: '0', ready: false, completed: [], paused: true, cause: 'unconfigured' })
  mock.report.value.order_nano = '0'
  await open(page)
  await expect(button(page, 'ازسرگیری پرداخت‌ها')).toBeDisabled()
  await button(page, 'توقف فوری پرداخت‌ها').click()
  await button(page, 'ازسرگیری پرداخت‌ها').click()
  await expect(page.locator('.sales')).toContainText('خرید فرگمنت تا تکمیل تنظیمات و تایید جدا بسته می‌مونه')
  await challenge(page)
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  expect(mock.requests.at(-1)?.action).toBe('resume')
  expect(mock.proofs).toEqual([])
})

test.describe('mobile sales', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })

  const section = (page: Page) => page.getByLabel('بخش مدیریت فروش')
  const foreground = (page: Page) => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  const limits = ['۱', '۰٫۱', '۲', '۳', '۴']
  const inputs = (page: Page) => page.locator('.sales .fields input')

  test('direct rates and four price rows use the current owner confirmation and history', async ({ page }) => {
    const mock = await fixture(page)
    mock.report.sales_revision = '19'
    mock.report.history.push({ at: mock.report.at!, value: report().value, revision: '7', completed: ['stars'],
      action: 'configure', reason: 'مرحله قبل', change_id: null, section: 'stars', paused: false })
    await open(page)
    await section(page).selectOption('products')
    await page.getByRole('combobox', { name: 'خدمت', exact: true }).selectOption('direct')
    const review = button(page, 'مرور قیمت خرید مستقیم مشتری')
    await expect(page.getByLabel('پرمیوم ۶ ماهه · سود')).toHaveValue('3.5')
    await page.getByLabel('استارز · حاشیه نوسان').fill('۰')
    await page.getByLabel('پرمیوم ۶ ماهه · سود').fill('۳٫۲۵')
    await page.getByLabel('پرمیوم ۱۲ ماهه · حداقل سود').fill('۴۹۹۹۹')
    await page.getByLabel('حداقل ذخیره').fill('۲٫۰۰۰۰۰۰۰۰۱')
    await page.getByLabel('هشدار کمبود').fill('۳')
    const refresh = page.getByLabel('فاصله دریافت نرخ')
    await refresh.fill('۰')
    await review.tap()
    await expect(refresh).toBeFocused()
    expect(mock.requests).toHaveLength(0)
    await refresh.fill('۷')
    await fits(page)
    await review.tap()
    await fits(page)
    await challenge(page)
    await backup(page)
    await expect(page.getByText('قیمت خرید مستقیم مشتری ذخیره شد.')).toBeVisible()
    expect(mock.requests).toHaveLength(1)
    expect(mock.requests[0]).toMatchObject({
      sales_revision: '19', trial: true, section: 'direct', revision: '7',
      value: { refresh_minutes: '7', low_nano: '3000000000', reserve_nano: '2000000001',
        stars: { buffer_bps: '0' }, premium_3: { profit_bps: '400' }, premium_6: { profit_bps: '325' },
        premium_12: { floor_toman: '49999' } },
    })
    await section(page).selectOption('history')
    await page.locator('.sales summary').first().click()
    await expect(page.locator('.sales')).toContainText('۴۹٬۹۹۹')
    await page.reload()
    await section(page).selectOption('products')
    await page.getByRole('combobox', { name: 'خدمت', exact: true }).selectOption('direct')
    await expect(refresh).toHaveValue('7')
    await review.tap()
    await expect(page.getByText('چیزی تغییر نکرده.')).toBeVisible()
    expect(mock.requests).toHaveLength(1)
  })
  async function fillLimits(page: Page) {
    await section(page).selectOption('limits')
    for (const [index, value] of limits.entries()) {
      const field = inputs(page).nth(index)
      await field.tap()
      await expect(field).toBeFocused()
      await field.fill(value)
    }
  }

  test('review and confirm only one section, preserve other drafts and accept explicit zero drift', async ({ page }) => {
    const mock = await fixture(page)
    Object.assign(mock.report, { completed: [], ready: false, paused: true, cause: 'unconfigured' })
    for (const k of keys(policyFields)) mock.report.value[k] = '0'
    for (const k of products) {
      const p = mock.report.value.products[k]
      p.enabled = false
      for (const field of keys(pricing)) p[field] = '0'
    }
    await open(page)
    await section(page).selectOption('circuit')
    await inputs(page).first().fill('۹')
    await fillLimits(page)
    await inputs(page).nth(2).fill('۰٫۵')
    await button(page, 'مرور محدودیت‌ها').tap()
    await expect(inputs(page).nth(2)).toBeFocused()
    await expect(inputs(page).nth(2)).toHaveAttribute('aria-invalid', 'true')
    await expect(page.getByRole('alert')).toContainText('سقف هر سفارش')
    await inputs(page).nth(2).fill('۲')
    await button(page, 'مرور محدودیت‌ها').tap()
    await expect(page.locator('.sales .detail')).toHaveCount(5)
    await challenge(page)
    await backup(page)
    await expect(page.getByText('محدودیت‌ها ذخیره شد.')).toBeVisible()
    const [change] = mock.requests
    expect(change.section).toBe('limits')
    expect(change.change_id).toMatch(/^[a-f0-9-]{36}$/)
    expect(change.value).toEqual({ order_nano: '1000000000', auto_nano: '100000000', minute_nano: '2000000000',
      hour_nano: '3000000000', day_nano: '4000000000' })
    await expect(button(page, 'ازسرگیری پرداخت‌ها')).toBeDisabled()
    await section(page).selectOption('circuit')
    await expect(inputs(page).first()).toHaveValue('۹')
    await section(page).selectOption('drift')
    await button(page, 'مرور کنترل تغییر قیمت').tap()
    await expect(page.locator('.sales .detail')).toContainText('ثبت نشده')
    await challenge(page)
    await backup(page)
    await expect(page.getByText('کنترل تغییر قیمت ذخیره شد.')).toBeVisible()
    expect(mock.requests[1]).toMatchObject({ revision: '8', section: 'drift', value: { drift_bps: '0' } })
    expect(mock.requests[1].change_id).not.toBe(change.change_id)
    await section(page).selectOption('products')
    await inputs(page).first().fill('۵۰')
    await button(page, 'مرور استارز').tap()
    await challenge(page)
    await backup(page)
    await expect(page.getByText('تنظیمات استارز ذخیره شد.')).toBeVisible()
    expect(mock.requests[2]).toMatchObject({ section: 'stars', revision: '9' })
    expect(mock.requests[2].value).toEqual(mock.report.value.products.stars)
    await expect(button(page, 'ازسرگیری پرداخت‌ها')).toBeDisabled()
    await section(page).selectOption('circuit')
    await expect(inputs(page).first()).toHaveValue('۹')
    await fits(page)
  })

  test('foreground latency and a session network failure keep inputs focused and editable', async ({ page }) => {
    await fixture(page)
    await open(page)
    await fillLimits(page)
    let release!: () => void
    const hold = new Promise<void>(resolve => { release = resolve })
    await page.route('**/api/session', async route => {
      await hold
      await route.abort()
    }, { times: 1 })
    const request = page.waitForRequest('**/api/session')
    await foreground(page)
    await request
    await expect(inputs(page).last()).toBeFocused()
    await expect(page.locator('.sales input:disabled')).toHaveCount(0)
    await inputs(page).last().fill('۵')
    release()
    await expect(page.getByRole('alert')).toContainText('بررسی اتصال')
    await expect(inputs(page).last()).toHaveValue('۵')
    await foreground(page)
    await expect(page.getByRole('alert')).toHaveCount(0)
    await expect(inputs(page).last()).toHaveValue('۵')
  })

  test('only same owner gets volatile drafts after expiry and logout clears them', async ({ page }) => {
    const mock = await fixture(page)
    await open(page)
    async function login() {
      await page.locator('#username').fill('fixture')
      await page.locator('#password').fill(crypto.randomUUID())
      await button(page, 'ورود به پنل').click()
      await expect(section(page)).toBeEnabled()
    }
    await fillLimits(page)
    mock.expired = true
    await foreground(page)
    await login()
    await expect(inputs(page).nth(1)).toHaveValue(limits[1])
    await button(page, 'خروج').click()
    await login()
    await section(page).selectOption('limits')
    await expect(inputs(page).first()).toHaveValue('3')
    await fillLimits(page)
    mock.session.sales_scope = crypto.randomUUID()
    mock.expired = true
    await foreground(page)
    await login()
    await section(page).selectOption('limits')
    await expect(inputs(page).first()).toHaveValue('3')
    expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0)
  })

  test('failed recheck blocks changes, unrelated history does not replace edits or count as confirmation', async ({ page }) => {
    const mock = await fixture(page)
    mock.dropReply = true
    await open(page)
    await fillLimits(page)
    await button(page, 'مرور محدودیت‌ها').tap()
    await challenge(page)
    await backup(page)
    const check = button(page, 'بررسی نتیجه ثبت')
    await expect(check).toBeVisible()
    await page.route('**/api/sales', route => route.abort(), { times: 1 })
    await check.click()
    await expect(button(page, 'گرفتن وضعیت تازه')).toBeVisible()
    await expect(button(page, 'مرور محدودیت‌ها')).toBeDisabled()
    await inputs(page).last().fill('۶')
    mock.report.history[0].change_id = crypto.randomUUID()
    await check.click()
    await expect(page.getByText(/ثبت این تغییر توی سابقه تایید نشد/)).toBeVisible()
    await expect(inputs(page).last()).toHaveValue('۶')
    await button(page, 'مرور محدودیت‌ها').tap()
    await challenge(page)
    await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
    expect(mock.requests[1].revision).toBe('8')
    expect(mock.requests[0].change_id).not.toEqual(mock.requests[1].change_id)
    expect(mock.proofs).toHaveLength(1)
  })

  test('visibility during a simulated passkey and lost response require history reconciliation without resend', async ({ page }) => {
    const mock = await fixture(page)
    mock.dropReply = mock.passkey = true
    await page.addInitScript(() => {
      // Playwright WebKit on Linux may not provide a platform authenticator.
      if (!window.PublicKeyCredential) Object.defineProperty(window, 'PublicKeyCredential', { value: class {} })
      if (!navigator.credentials) Object.defineProperty(navigator, 'credentials', { value: {} })
      navigator.credentials.get = async options => {
        if (options?.publicKey?.userVerification !== 'required') throw new Error()
        document.dispatchEvent(new Event('visibilitychange'))
        const result = Object.create(PublicKeyCredential.prototype)
        result.toJSON = () => ({ type: 'public-key' })
        return result
      }
    })
    await open(page)
    await fillLimits(page)
    await button(page, 'مرور محدودیت‌ها').tap()
    await challenge(page)
    await button(page, 'تایید با کلید عبور').click()
    await expect(button(page, 'بررسی نتیجه ثبت')).toBeVisible()
    await expect(inputs(page).first()).toHaveValue('۱')
    await expect(button(page, 'مرور محدودیت‌ها')).toBeDisabled()
    await button(page, 'بررسی نتیجه ثبت').click()
    await expect(page.getByText(/نتیجه از سابقه تایید شد/)).toBeVisible()
    expect(mock.paths.at(-1)).toBe('GET /api/sales')
    expect(mock.proofs).toEqual(['passkey'])
    expect(mock.requests).toHaveLength(1)
  })
})

test('history rollback only proposes the selected section at the current revision', async ({ page }) => {
  const mock = await fixture(page)
  const previous = report().value
  previous.drift_bps = '0'
  previous.products.stars.min_units = '100'
  mock.report.history.push({ at: mock.report.at!, value: previous, revision: '6', completed: ['drift', 'stars'],
    action: 'configure', reason: 'مرحله قبل', change_id: null, section: null, paused: true })
  await open(page)
  await button(page, 'سابقه تغییرات').click()
  await page.locator('.sales summary').click()
  await button(page, 'مرور بازگردانی کنترل تغییر قیمت').click()
  await expect(page.locator('.sales .detail')).toHaveCount(1)
  await challenge(page)
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  const [change] = mock.requests
  expect(change).toMatchObject({ section: 'drift', revision: '7', action: 'configure' })
  expect(change.value).toEqual({ drift_bps: '0' })
  expect(mock.proofs).toEqual([])
})
