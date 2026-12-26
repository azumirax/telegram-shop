import { expect, test, type Page } from '@playwright/test'
import { owner } from './fixture'
import type { Snapshot } from '../src/ton'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const at = '2026-12-26T04:07:00Z'
const id = '11111111-1111-4111-8111-111111111111'
const trial: Snapshot = {
  revision: '1', trial: true,
  value: {
    pricing: {
      min_nano: '1', max_nano: '9223372036854775807', markup_bps: '500', markup_toman: '0',
      max_fee_toman: '9900', min_profit_toman: '5555', max_age_seconds: '360', quote_seconds: '80', refresh_minutes: '5',
    },
    reserve_nano: '100', low_stock_nano: '1000000000', sale_enabled: true, deposit_enabled: true,
    deposit_seconds: '600', deposit_min_nano: '123456789', deposit_max_nano: '2000000000',
  },
}
const report = {
  stock: { nano: '1000000000', cost: '708000', held: '100000000' }, available: '900000000', low_stock: true,
  pending: '0', held_toman: '0', revenue: '743400', cost: '708000', fee: '7080', profit: '28320', debited: '743400',
  issues: '0', matches: true,
}
const sale = {
  id, at, payment_id: '22222222-2222-4222-8222-222222222222', state: 'delivered', nano: '1000000000',
  total: '743400', paid: '743400', cost: '708000', fee: '7080', fee_nano: '10000000', profit: '28320', receipt: 'f'.repeat(64),
}
const deposit = { tx: 'a'.repeat(64), invoice_id: id, state: 'amount', at, expires_at: at, nano: '999999999',
  expected_nano: '1000000000', amount: '708000' }

async function setup(page: Page) {
  const state = owner()
  const mock = { state, snapshot: structuredClone(trial), writes: [] as Record<string, unknown>[], calls: [] as URL[], status: 200 }
  await page.route('**/api/**', async route => {
    const request = route.request(), url = new URL(request.url())
    mock.calls.push(url)
    const path = url.pathname.slice(5)
    if (path === 'session') return route.fulfill({ json: state })
    if (request.method() === 'POST') {
      expect(request.headers()['x-csrf-token']).toBe(state.csrf)
      const body = request.postDataJSON()
      mock.writes.push(body)
      if (mock.status !== 200) return route.fulfill({ status: mock.status, json: {} })
      if (path === 'ton/settings') {
        mock.snapshot = { revision: String(BigInt(body.revision) + 1n), value: body.value, trial: true }
      } else if (path === 'ton/status') {
        return route.fulfill({ json: { status: 'ok', available: true, price: '295000.000000001', received_at: at } })
      }
    }
    if (path === 'ton/settings') return route.fulfill({ json: mock.snapshot })
    if (path === 'ton/status') return route.fulfill({ json: { status: 'idle', available: false } })
    if (path === 'ton/orders') return route.fulfill({ json: { items: [sale], total: 1, summary: report } })
    if (path === 'ton/deposits') return route.fulfill({ json: { items: [deposit], total: 1 } })
    if (path === 'ton/history') return route.fulfill({ json: {
      items: [{ at, revision: '2', role: 'owner', by_self: true, reason: 'آزمون تغییر',
        previous: trial.value, current: mock.snapshot.value }], more: false,
    } })
    if (path === 'deposits') return route.fulfill({ json: { items: [], total: 0 } })
    return route.fulfill({ status: 404 })
  })
  return mock
}
async function fits(page: Page) {
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
}
async function settings(page: Page) {
  await page.goto('./')
  await page.getByRole('navigation').getByRole('button', { name: /^تنظیمات( فروشگاه)?$/ }).click()
  await button(page, 'خرید و واریز TON').click()
  await expect(page.getByLabel('فاصله دریافت نرخ')).toBeVisible()
}

test('owner opens orders from bot link and inspects exact costs and deposit mismatches', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./#ton')
  await expect(page.locator('article')).toContainText('تحویل شد')
  expect(mock.calls.filter(r => r.pathname === '/api/deposits')).toHaveLength(0)
  await page.locator('summary').filter({ hasText: 'دفترکل' }).click()
  await expect(page.getByRole('main')).toContainText('۷۰۸٬۰۰۰ تومان')
  await fits(page)
  await page.setViewportSize({ width: 360, height: 785 })
  await fits(page)
  await button(page, 'جزئیات').click()
  await expect(page.locator('main')).toContainText('0.01 TON')
  await fits(page)
  await button(page, 'بازگشت').click()
  await button(page, 'واریزهای TON').click()
  await page.getByLabel('وضعیت', { exact: true }).selectOption('review')
  await expect(page.locator('article')).toContainText('مقدار فرق داره')
  expect(mock.calls.at(-1)?.searchParams.get('state')).toBe('review')
  await button(page, 'جزئیات').click()
  await expect(page.locator('main')).toContainText('0.999999999 TON')
  await expect(page.locator('main')).toContainText('ثبت نشده')
  await fits(page)
  await button(page, 'بررسی دوباره وضعیت').click()
  await expect(page.getByText(deposit.tx)).toBeVisible()
  expect(mock.writes).toHaveLength(0)
})

test('settings retain 64-bit precision, validate changes and require confirmation', async ({ page }) => {
  const mock = await setup(page)
  await settings(page)
  await page.getByLabel('فاصله دریافت نرخ').fill('۳')
  await page.getByRole('textbox', { name: 'سود درصدی (٪)' }).fill('۴٫۷۵')
  await button(page, 'فروش و واریز').click()
  await expect(page.getByLabel('حداکثر خرید')).toHaveValue('9223372036.854775807')
  await page.getByLabel('حداقل واریز').fill('3')
  await button(page, 'مرور تغییرات').click()
  await expect(page.getByRole('alert')).toContainText('بازه واریز')
  await page.getByLabel('حداقل واریز').fill('0.000000001')
  await page.getByLabel('دلیل تغییر').fill('آزمون تغییر')
  await button(page, 'مرور تغییرات').click()
  await expect(page.getByRole('dialog')).toContainText('4.75')
  expect(mock.writes).toHaveLength(0)
  await page.setViewportSize({ width: 360, height: 785 })
  await fits(page)
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.writes).toHaveLength(1)
  expect(mock.writes[0]).toMatchObject({ revision: '1', reason: 'آزمون تغییر', confirmed: true,
    value: { deposit_min_nano: '1', pricing: { refresh_minutes: '3', markup_bps: '475', max_nano: '9223372036854775807' } } })
  await fits(page)
  await button(page, 'سابقه تغییرات TON').click()
  await page.getByText('نسخه 2', { exact: false }).click()
  await expect(page.locator('main')).toContainText('آزمون تغییر')
  await fits(page)
  await button(page, 'اتصال سرویس‌ها').click()
  await expect(page.locator('main')).toContainText('V5R1')
  await expect(page.locator('main input')).toHaveCount(0)
  await button(page, 'بررسی اتصال').click()
  await expect(page.locator('main')).toContainText('295000.000000001')
  expect(mock.writes[1]).toEqual({})
  await fits(page)
})

test('first owner trial previews the full draft, supports fixed profit and stays off until confirmed', async ({ page }) => {
  const mock = await setup(page)
  const empty = { pricing: null, sale_enabled: false, deposit_enabled: false, reserve_nano: '0',
    low_stock_nano: '0', deposit_seconds: '600', deposit_min_nano: null, deposit_max_nano: null }
  const defaults = {
    ...empty, reserve_nano: '100000000', low_stock_nano: '500000000',
    deposit_min_nano: '100000000', deposit_max_nano: '2000000000',
    pricing: {
      min_nano: '100000000', max_nano: '150000000000', markup_bps: '500', markup_toman: '0',
      max_fee_toman: '1000', min_profit_toman: '1000', max_age_seconds: '300', quote_seconds: '180', refresh_minutes: '5',
    },
  }
  mock.snapshot = { revision: '0', trial: true, value: empty, trial_defaults: defaults }
  await page.setViewportSize({ width: 360, height: 785 })
  await settings(page)
  await expect(page.locator('main')).toContainText('هنوز ذخیره نشدن')
  await expect(page.getByLabel('مهلت تایید خرید')).toHaveValue('180')
  await expect(page.getByRole('textbox', { name: 'سود درصدی (٪)' })).toHaveValue('5')
  await page.getByLabel('روش سود').selectOption({ label: 'مبلغ ثابت برای هر سفارش' })
  await page.getByLabel('سود ثابت هر سفارش').fill('۵۰۰۰')
  await button(page, 'فروش و واریز').click()
  await expect(page.getByLabel('حداکثر خرید')).toHaveValue('150')
  await expect(page.getByLabel('حداکثر واریز')).toHaveValue('2')
  await expect(page.getByLabel('فروش آزمایشی')).not.toBeChecked()
  await expect(page.getByLabel('واریز آزمایشی')).not.toBeChecked()
  await page.getByLabel('فروش آزمایشی').check()
  await page.getByLabel('دلیل تغییر').fill('ساخت نسخه آزمایش')
  await button(page, 'مرور تغییرات').click()
  await expect(page.getByRole('dialog')).toContainText('حداکثر خرید')
  await expect(page.getByRole('dialog')).toContainText('5000')
  await fits(page)
  expect(mock.writes).toHaveLength(0)
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  await expect(page.locator('main')).not.toContainText('هنوز ذخیره نشدن')
  expect(mock.writes).toEqual([{ revision: '0', reason: 'ساخت نسخه آزمایش', confirmed: true, value: {
    ...defaults, sale_enabled: true, pricing: { ...defaults.pricing, markup_toman: '5000', markup_bps: '0' },
  } }])
})

test('delegated editor only changes interval, stale save needs a new read', async ({ page }) => {
  const mock = await setup(page)
  mock.state.role = 'manager'
  mock.state.permissions = ['settings.view', 'settings.edit']
  await settings(page)
  await expect(page.getByLabel('سقف کارمزد')).toBeDisabled()
  await expect(button(page, 'اتصال سرویس‌ها')).toHaveCount(0)
  await expect(button(page, 'سابقه تغییرات TON')).toHaveCount(0)
  await page.getByLabel('فاصله دریافت نرخ').fill('2')
  await page.getByLabel('دلیل تغییر').fill('تغییر فاصله')
  mock.status = 409
  await button(page, 'مرور تغییرات').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('alert')).toContainText('عوض شده')
  await button(page, 'دریافت آخرین نسخه').click()
  await expect(page.getByLabel('فاصله دریافت نرخ')).toHaveValue('5')
  expect(mock.writes).toHaveLength(1)
})
