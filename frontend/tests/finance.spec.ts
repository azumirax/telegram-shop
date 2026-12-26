import { expect, test, type Page } from '@playwright/test'
import type { Policy } from '../src/business'
import { owner } from './fixture'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const at = '2026-12-24T06:58:00Z'
const customer = { user_id: 12345, verified_at: at, full_at: null, phone_suffix: '0000', created_at: at,
  balance: 400000, remaining: 250000 }
const id = '10000000-1000-4000-8000-100000000000'
const deposit = { id, user_id: customer.user_id, level: 1, amount: 200000, method: 'card', state: 'review',
  created_at: at, received_at: at, has_receipt: true, issue: false,
  revision: 2, reason: '', issue_reason: '', related_id: null as string | null }
const initial: Policy = { revision: 1, rules: {
  channels: [], support: null, sms: { template_id: null, parameter: 'CODE', ttl_seconds: 120,
    resend_seconds: 60, max_attempts: 5, hourly_limit: 5 },
  phone_limit: 650000, full_limit: 10000000, day_start_minutes: 0, methods: ['manual'],
  minimum: 50000, maximum: 1000000, notify_reviewers: false,
} }

async function setup(page: Page) {
  const mock = { state: owner(), policy: structuredClone(initial), status: 0, detail: '', writes: [] as Record<string, unknown>[],
    customer: structuredClone(customer), requests: [] as URL[], imageStatus: 0, deposit: structuredClone(deposit) }
  const image = await page.evaluate(() => document.createElement('canvas').toDataURL('image/jpeg').split(',')[1])
  await page.route('**/api/**', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const name = url.pathname.substring(5)
    mock.requests.push(url)
    if (name === 'session') return route.fulfill({ json: mock.state })
    if (name === 'deposits/' + id + '/receipt') {
      expect(req.method()).toBe('GET')
      if (mock.imageStatus) return route.fulfill({ status: mock.imageStatus })
      return route.fulfill({ body: Buffer.from(image, 'base64'), contentType: 'image/jpeg' })
    }
    if (name === 'credit-info') {
      expect(url.searchParams.get('user_id')).toBe(String(customer.user_id))
      return route.fulfill({ json: { customer: mock.customer, enabled: true, minimum: 50000, maximum: 1000000 } })
    }
    if (req.method() === 'POST') {
      expect(req.headers()['x-csrf-token']).toBe(mock.state.csrf)
      const payload = req.postDataJSON()
      mock.writes.push(payload)
      if (mock.status) return route.fulfill({ status: mock.status, json: { detail: mock.detail } })
      if (name === 'rules') mock.policy = { revision: mock.policy.revision + 1, rules: payload.rules }
      else if (name === 'discrepancy') {
        mock.deposit.issue = !payload.resolved
        mock.deposit.revision++
        return route.fulfill({ json: { state: payload.resolved ? 'resolved' : 'issue' } })
      } else return route.fulfill({ json: { state: payload.approve === false ? 'rejected' : 'settled' } })
    }
    if (name === 'rules') return route.fulfill({ json: mock.policy })
    const entries = {
      customers: [mock.customer], deposits: [mock.deposit],
      reconciliation: [{ ...customer, verified_at: undefined, matches: false, journal_total: 1, settled_total: 2 }],
      journal: [{ id: 1, deposit_id: id, user_id: customer.user_id, amount: 200000, balance_after: 600000, method: 'card', at }],
      'rules/history': [{ revision: 2, actor_id: 1, at, reason: 'آزمون', previous: initial.rules, current_value: mock.policy.rules }],
    }
    const items = entries[name as keyof typeof entries]
    if (!items) return route.fulfill({ status: 404 })
    return route.fulfill({ json: { items, total: items.length, summary: { review: 1, unknown: 0, credited_today: 0 } } })
  })
  return mock
}
async function fits(page: Page) {
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
}
const mobile = { width: 360, height: 800 }

test('gateway rows show exact rial and sandbox flags without manual receipt decisions', async ({ page }) => {
  const mock = await setup(page)
  Object.assign(mock.deposit, { method: 'gateway', state: 'unknown', sandbox: true, has_receipt: false, received_at: null,
    issue: true, gateway_status: 'overpaid', expected_rial: 2000013, received_rial: 2000014 })
  await page.goto('./')
  await button(page, 'امور مالی').click()
  const row = page.locator('article')
  await expect(row).toContainText('آزمایشی')
  await expect(row).toContainText('اضافه‌واریز')
  await expect(row).toContainText('مبلغ درگاه ۲٬۰۰۰٬۰۱۳ ریال')
  await expect(row).toContainText('دریافتی ۲٬۰۰۰٬۰۱۴ ریال')
  await expect(row).toContainText('۲۰۰٬۰۰۰ تومان')
  await expect(row.getByRole('button')).toHaveCount(0)
  await fits(page)
  await page.setViewportSize(mobile)
  Object.assign(mock.deposit, { issue: false, gateway_status: 'partially_paid', received_rial: 120000 })
  await button(page, 'دریافت دوباره').click()
  await expect(row).toContainText('پرداخت ناقص')
  await expect(row).toContainText('دریافتی ۱۲۰٬۰۰۰ ریال')
  await fits(page)
  Object.assign(mock.deposit, { state: 'settled', gateway_status: 'succeeded', received_rial: 2000013 })
  await button(page, 'دریافت دوباره').click()
  await expect(row).toContainText('ثبت اعتبار آزمایشی')
  expect(mock.writes).toHaveLength(0)
})

test('gateway follows the provider and stays in methods while editing other rules', async ({ page }) => {
  const mock = await setup(page)
  mock.policy.rules.methods.push('gateway', 'card')
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, 'روش‌های شارژ').click()
  await expect(page.getByLabel('درگاه بزن به کارت')).toHaveCount(0)
  await expect(page.getByLabel('کارت به کارت')).toHaveCount(0)
  await page.getByLabel('حداقل مبلغ').fill('۶۰۰۰۰')
  await page.getByLabel('دلیل تغییر').fill('تغییر روش شارژ')
  await button(page, 'ذخیره تغییرات').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.policy.rules.methods).toEqual(['manual', 'gateway', 'card'])
  await button(page, 'عضویت').click()
  await button(page, 'افزودن کانال').click()
  await page.getByLabel('عنوان کانال').fill('فروشگاه')
  await page.getByLabel('شناسه عددی کانال').fill('-100000')
  await page.getByLabel('لینک عضویت').fill('https://t.me/shop_example')
  await page.getByLabel('دلیل تغییر').fill('افزودن کانال')
  await button(page, 'ذخیره تغییرات').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.policy.rules.methods).toEqual(['manual', 'gateway', 'card'])
  expect(mock.policy.rules.minimum).toBe(60000)
})

test('owner configures limits with revision and reason, stale saves never overwrite a new revision', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, 'احراز و سقف‌ها').click()
  await page.getByLabel('احراز کامل').fill('۳٬۰۰۰٬۰۰۰')
  await page.getByLabel('دلیل تغییر').fill('تغییر سقف')
  await page.setViewportSize(mobile)
  await fits(page)
  await button(page, 'ذخیره تغییرات').click()
  await button(page, 'تایید و ذخیره').dblclick()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.writes).toEqual([{ rules: { ...initial.rules, full_limit: 3000000 }, confirmed: true, reason: 'تغییر سقف', revision: 1 }])
  await button(page, 'سابقه').click()
  await page.locator('summary').click()
  await expect(page.locator('details')).toContainText('۳٬۰۰۰٬۰۰۰')
  await button(page, 'روش‌های شارژ').click()
  await page.getByLabel('حداقل مبلغ').fill('۵۵۰۰۰')
  await page.getByLabel('دلیل تغییر').fill('آزمون')
  mock.status = 409
  await button(page, 'ذخیره تغییرات').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('alert')).toContainText('آخرین اطلاعات')
  await expect(button(page, 'ذخیره تغییرات')).toBeDisabled()
  await button(page, 'دریافت آخرین نسخه').click()
  await expect(page.getByLabel('حداقل مبلغ')).toHaveValue('50000')
})

test('card review requires bank verification, blocks duplicate transfers and permits rejection separately', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./')
  await button(page, 'امور مالی').click()
  await button(page, 'بررسی').click()
  await expect(page.getByAltText('تصویر رسید')).toBeVisible()
  await expect(page.getByText('تایید شماره')).toBeVisible()
  await page.getByLabel('دلیل بررسی').fill('تطبیق بانک')
  await page.getByLabel('مبلغ واقعی').fill('۲۰۰۰۰۰')
  await page.getByLabel('شناسه انتقال').fill('۰۰۰۱۲۳')
  await expect(button(page, 'مرور و ثبت نتیجه')).toBeDisabled()
  await page.getByRole('checkbox').check()
  await button(page, 'مرور و ثبت نتیجه').click()
  await expect(page.getByRole('dialog')).toContainText('000123')
  await page.keyboard.press('Escape')
  expect(mock.writes).toHaveLength(0)
  await button(page, 'مرور و ثبت نتیجه').click()
  mock.status = 409
  mock.detail = 'duplicate_transfer'
  await button(page, 'تایید و ثبت').dblclick()
  await expect(page.getByRole('alert')).toContainText('واریز دیگری')
  expect(mock.writes).toEqual([{ amount: 200000, user_id: customer.user_id, id, transfer: '000123',
    revision: 2, confirmed: true, approve: true, bank_amount: 200000, resolved: false, matched: true, reason: 'تطبیق بانک' }])
  await expect(button(page, 'مرور و ثبت نتیجه')).toHaveCount(0)
  await button(page, 'بازگشت').click()
  await button(page, 'بررسی').click()
  mock.status = 0
  await page.getByLabel('تصمیم').selectOption('reject')
  await page.getByLabel('دلیل رد').fill('عدم تطبیق')
  await expect(button(page, 'مرور و ثبت نتیجه')).toBeDisabled()
  await page.getByLabel('وضعیت وجه').selectOption({ index: 1 })
  await button(page, 'مرور و ثبت نتیجه').click()
  await button(page, 'تایید و ثبت').click()
  await expect(page.getByText('رسید رد شد. موجودی تغییر نکرد.')).toBeVisible()
  expect(mock.writes[1]).toMatchObject({ approve: false, matched: false, resolved: true, bank_amount: null, transfer: null })
})

test('manual deposits respect remaining allowance, preserve request identity and lock on uncertain response', async ({ page }) => {
  const mock = await setup(page)
  await page.setViewportSize(mobile)
  await page.goto('./')
  await button(page, 'مالی').click()
  await expect(button(page, 'بررسی')).toBeVisible()
  await fits(page)
  await button(page, 'شارژ دستی').click()
  await page.getByLabel('شناسه تلگرام کاربر').fill('۱۲۳۴۵')
  await button(page, 'بررسی کاربر').click()
  await page.getByLabel('مبلغ به تومان').fill('۲۵۱۰۰۰')
  await page.getByLabel('شناسه انتقال').fill('Ab۰۱۲۳')
  await page.getByLabel('دلیل تغییر').fill('شارژ نمونه')
  await expect(button(page, 'بررسی شارژ')).toBeDisabled()
  await page.getByLabel('مبلغ به تومان').fill('۲۵۰٬۰۰۰')
  await fits(page)
  for (const status of [422, 503]) {
    mock.status = status
    await button(page, 'بررسی شارژ').click()
    await button(page, 'تایید شارژ').click()
    await expect(page.getByRole('alert')).toBeVisible()
  }
  expect(mock.writes).toHaveLength(2)
  expect(mock.writes[0]).toMatchObject({ user_id: 12345, amount: 250000, transfer: 'AB0123', confirmed: true })
  expect(mock.writes[0].id).toMatch(/^[a-f0-9-]{36}$/)
  expect(mock.writes[0]).toEqual(mock.writes[1])
  await expect(page.getByRole('alert')).toContainText('نتیجه مشخص نیست')
  await expect(button(page, 'بررسی شارژ')).toHaveCount(0)
})

test('profiles, reconciliation and journal are restricted to the owner', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./')
  await button(page, 'کاربران').click()
  await button(page, 'مشاهده').click()
  await expect(page.getByText('تایید شماره')).toBeVisible()
  await expect(button(page, 'بررسی ارتقا')).toHaveCount(0)
  expect(mock.writes).toHaveLength(0)
  await button(page, 'امور مالی').click()
  await button(page, 'تطبیق موجودی').click()
  await button(page, 'مغایرت').click()
  await expect(page.getByText('سند ۱')).toBeVisible()
  expect(mock.requests.at(-1)?.searchParams.get('q')).toBe('12345')
  mock.state.role = 'manager'
  mock.state.permissions = ['settings.view']
  await button(page, 'تنظیمات فروشگاه').click()
  for (const label of ['احراز و سقف‌ها', 'کاربران', 'امور مالی']) await expect(button(page, label)).toHaveCount(0)
})

test('owner can order mandatory channels and preview without exposing support or invitation URLs in history', async ({ page }) => {
  const mock = await setup(page)
  await page.setViewportSize(mobile)
  await page.goto('./')
  await button(page, 'تنظیمات').click()
  await button(page, 'عضویت').click()
  for (const [i, title] of ['اخبار', 'فروشگاه'].entries()) {
    await button(page, 'افزودن کانال').click()
    await page.getByLabel('عنوان کانال').nth(i).fill(title)
    await page.getByLabel('شناسه عددی کانال').nth(i).fill('-1000' + i)
    await page.getByLabel('لینک عضویت').nth(i).fill('https://t.me/example' + i)
    await page.getByRole('checkbox').nth(i).check()
  }
  await button(page, 'بالاتر').last().click()
  await fits(page)
  await page.getByLabel('دلیل تغییر').fill('مرتب کردن کانال‌ها')
  await button(page, 'ذخیره تغییرات').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.policy.rules.channels.map(c => c.chat_id)).toEqual([-10001, -10000])
  await button(page, 'سابقه').click()
  await page.locator('summary').click()
  await expect(page.locator('details')).toContainText('فروشگاه')
  await expect(page.locator('details')).not.toContainText('https://t.me/')
})

test('receipt-only manager retries private image and reports an unmatched deposit without loading accounts', async ({ page }) => {
  const mock = await setup(page)
  mock.state.role = 'manager'
  mock.state.permissions = ['receipt.review']
  mock.imageStatus = 503
  await page.setViewportSize(mobile)
  await page.goto('./')
  await expect(button(page, 'شارژ دستی')).toHaveCount(0)
  await button(page, 'بررسی').click()
  await expect(page.getByRole('alert')).toContainText('بارگیری نشد')
  await expect(page.getByRole('checkbox')).toBeDisabled()
  mock.imageStatus = 0
  await button(page, 'بارگیری دوباره').click()
  const photo = page.getByAltText('تصویر رسید')
  await expect(photo).toBeVisible()
  const url = await photo.getAttribute('src')
  await fits(page)
  await page.getByLabel('مبلغ واقعی').fill('۱۸۰۰۰۰')
  await expect(page.getByRole('alert')).toContainText('مبلغ‌ها برابر نیستند')
  await page.getByLabel('تصمیم').selectOption('discrepancy')
  await page.getByLabel('شناسه انتقال').fill('۱۲۳abc')
  await page.getByLabel('دلیل بررسی').fill('اختلاف مبلغ واقعی و درخواست')
  await button(page, 'مرور و ثبت نتیجه').click()
  await button(page, 'تایید و ثبت').dblclick()
  await button(page, 'پیگیری').click()
  await expect(page.getByText('تا تعیین تکلیف مالک', { exact: false })).toBeVisible()
  await expect(button(page, 'مرور و ثبت نتیجه')).toHaveCount(0)
  expect(await page.evaluate(async src => fetch(src!).then(() => true, () => false), url)).toBe(false)
  expect(mock.writes).toEqual([{ id, revision: 2, amount: 200000, user_id: customer.user_id, confirmed: true,
    bank_amount: 180000, transfer: '123ABC', resolved: false, reason: 'اختلاف مبلغ واقعی و درخواست' }])
  expect([...new Set(mock.requests.map(req => req.pathname))]).toEqual([
    '/api/session', '/api/deposits', '/api/deposits/' + id + '/receipt', '/api/discrepancy',
  ])
})

test('resolving a claim on an old expired request never submits a credit', async ({ page }) => {
  const mock = await setup(page)
  const related = '20000000-2000-4000-8000-100000000000'
  Object.assign(mock.deposit, { state: 'expired', issue: true, related_id: related, has_receipt: false,
    issue_reason: 'payment_followup', history: [
      { actor_id: customer.user_id, created_at: at, event: 'late', reason: 'late_payment', related_id: null, bank_amount: null },
      { actor_id: 9, created_at: at, event: 'duplicate', reason: 'duplicate_transfer', related_id: related, bank_amount: 170000 },
    ] })
  await page.goto('./')
  await button(page, 'امور مالی').click()
  await page.getByLabel('وضعیت واریز').selectOption('issue')
  await button(page, 'پیگیری').click()
  await expect(page.getByText(related).first()).toBeVisible()
  await expect(page.getByText('کاربر پیگیری واریز را درخواست کرده است.')).toBeVisible()
  await page.getByText('سابقه واریز').click()
  const history = page.locator('details')
  await expect(history).not.toContainText(/duplicate_transfer|late_payment/)
  await expect(history).toContainText('شناسه بانکی تکراری')
  await expect(history).toContainText('۱۷۰٬۰۰۰ تومان')
  await expect(history.getByText(related)).toBeVisible()
  await page.setViewportSize(mobile)
  await fits(page)
  await expect(page.getByLabel('تصمیم')).toHaveCount(0)
  await page.getByLabel('نتیجه پیگیری').fill('واریز قبلا ثبت شده است')
  await button(page, 'مرور و ثبت نتیجه').click()
  await button(page, 'تایید و ثبت').click()
  await expect(page.getByText('پیگیری مغایرت پایان یافت.', { exact: false })).toBeVisible()
  expect(mock.writes).toHaveLength(1)
  expect(mock.writes[0]).toMatchObject({ resolved: true, bank_amount: null, transfer: null })
  expect(mock.requests.some(r => r.pathname.endsWith('/review') || r.pathname.endsWith('/credit'))).toBe(false)
})

test('credit-only manager can load just the requested account and submit one manual credit', async ({ page }) => {
  const mock = await setup(page)
  mock.state.role = 'manager'
  mock.state.permissions = ['wallet.credit']
  await page.goto('./')
  await page.getByLabel('شناسه تلگرام کاربر').fill('۱۲۳۴۵')
  await button(page, 'بررسی کاربر').click()
  await expect(button(page, 'مشاهده دفترکل')).toHaveCount(0)
  await page.getByLabel('مبلغ به تومان').fill('۸۰۰۰۰')
  await page.getByLabel('شناسه انتقال').fill('ABCD۸۸')
  await page.getByLabel('دلیل تغییر').fill('واریز دستی')
  await button(page, 'بررسی شارژ').click()
  await button(page, 'تایید شارژ').dblclick()
  await expect(page.getByRole('status')).toContainText('تایید شد')
  expect(mock.writes).toHaveLength(1)
  expect(mock.requests.map(req => req.pathname)).toEqual(['/api/session', '/api/credit-info', '/api/credit'])
})

test('notification settings are ordinary, changing the shared amount is sensitive', async ({ page }) => {
  const mock = await setup(page)
  mock.policy.rules.methods.push('card', 'gateway')
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, 'روش‌های شارژ').click()
  await page.getByLabel('اعلان رسید').check()
  await expect(page.getByLabel('دلیل تغییر')).toHaveCount(0)
  await button(page, 'ذخیره تغییرات').click()
  await expect(page.getByRole('dialog')).not.toContainText('دلیل تغییر')
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.writes).toHaveLength(1)
  expect(mock.writes[0]).toMatchObject({ reason: '', rules: { notify_reviewers: true, methods: ['manual', 'card', 'gateway'] } })
  await page.getByLabel('اعلان رسید').uncheck()
  await page.getByLabel('حداقل مبلغ').fill('۷۰۰۰۰')
  await expect(page.getByLabel('دلیل تغییر')).toBeVisible()
  await expect(button(page, 'ذخیره تغییرات')).toBeDisabled()
})

test('trial owner shows isolated credit, no verified phone or real journal', async ({ page }) => {
  const mock = await setup(page)
  Object.assign(mock.customer, { trial: true, verified_at: null, phone_suffix: null, balance: 0, remaining: 650000 })
  await page.goto('./')
  await button(page, 'کاربران').click()
  await expect(page.getByText('سطح اول آزمایشی')).toBeVisible()
  await button(page, 'مشاهده').click()
  await expect(page.getByText('انجام نشده')).toBeVisible()
  await expect(page.getByText('موجودی آزمایشی')).toBeVisible()
  await expect(page.getByText('۶۵۰٬۰۰۰ تومان')).toBeVisible()
  await expect(button(page, 'مشاهده دفترکل')).toHaveCount(0)
  await button(page, 'شارژ دستی').click()
  await page.getByLabel('مبلغ به تومان').fill('۶۵۰۰۰۰')
  await page.getByLabel('شناسه انتقال').fill('AB۱۲۳۴')
  await page.getByLabel('دلیل تغییر').fill('شارژ آزمایشی')
  await expect(button(page, 'بررسی شارژ')).toBeEnabled()
  await button(page, 'بررسی شارژ').click()
  await expect(page.getByRole('dialog')).toContainText('شارژ آزمایشی است و موجودی واقعی را تغییر نمی‌دهد.')
  await page.keyboard.press('Escape')
  await page.getByLabel('مبلغ به تومان').fill('۶۵۰۰۰۱')
  await expect(button(page, 'بررسی شارژ')).toBeDisabled()
  expect(mock.writes).toHaveLength(0)
})
