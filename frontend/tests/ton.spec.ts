import type { Wallets, Proposal } from '../src/tonWallets'
import { expect, test, type Page, type Route } from '@playwright/test'
import { owner } from './fixture'
import type { Snapshot } from '../src/ton'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
async function approve(page: Page) {
  await page.getByLabel('رمز حساب مالک').fill(crypto.randomUUID())
  await page.getByLabel('کد برنامه احراز هویت').fill(String(Math.floor(100000 + Math.random() * 900000)))
  await button(page, 'تایید با رمز و کد برنامه').click()
}
function verifier() {
  let challenge = '', path = '', intent: object = {}
  return {
    start(route: Route) {
      challenge = crypto.randomUUID()
      path = route.request().url().replace(/\/challenge$/, '')
      intent = route.request().postDataJSON()
      return route.fulfill({ json: { challenge, expires_in: 60, publicKey: null, fallback: true } })
    },
    read(route: Route, protectedWrite: boolean) {
      const { proof, ...body } = route.request().postDataJSON()
      if (protectedWrite) {
        expect(route.request().url()).toBe(path)
        expect(challenge.length > 0 && proof?.challenge === challenge && !!proof.password && /^\d{6}$/.test(proof.code)).toBe(true)
        expect(body).toEqual(intent)
        challenge = ''
      } else expect(!!proof).toBe(false)
      return body
    },
  }
}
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
  breakdown: { purchase_toman: '700000', trade_toman: '1000', withdrawal_toman: '2000', conversion_toman: '4000',
    other_toman: '1000', difference_toman: '2222', network_purchase_toman: '7000', network_trade_toman: '10',
    network_withdrawal_toman: '20', network_conversion_toman: '40', network_other_toman: '10', network_difference_toman: '22' },
  total: '743400', paid: '743400', cost: '708000', fee: '7080', fee_nano: '10000000', profit: '28320', receipt: 'f'.repeat(64),
}
const deposit = { tx: 'a'.repeat(64), invoice_id: id, state: 'amount', at, expires_at: at, nano: '999999999',
  expected_nano: '1000000000', amount: '708000' }

async function setup(page: Page) {
  const state = owner(), proof = verifier()
  const mock = { state, snapshot: structuredClone(trial), writes: [] as Record<string, unknown>[], calls: [] as URL[], status: 200,
    supply: { items: [] as object[], stock: { nano: '10000000000', held: '0', cost: '7000000' } },
    review: { revision: '0', items: [] as object[] },
    risk: { revision: '0', history: [] as object[], value: {
      max_age_ms: '5000', skew_ms: '1000', timeout_ms: '3000', spread_bps: '50', jump_bps: '200', slippage_pips: '5000',
    } },
  }
  await page.route('**/api/**', async route => {
    const request = route.request(), url = new URL(request.url())
    mock.calls.push(url)
    const path = url.pathname.slice(5)
    if (path === 'session') return route.fulfill({ json: state })
    if (request.method() === 'POST') {
      expect(request.headers()['x-csrf-token']).toBe(state.csrf)
      if (path.endsWith('/challenge')) return proof.start(route)
      const body = proof.read(route, ['ton/settings', 'ton/supply', 'ton/risk'].includes(path) && state.role === 'owner')
      mock.writes.push(body)
      if (mock.status !== 200) return route.fulfill({ status: mock.status, json: {} })
      if (path === 'ton/settings') {
        mock.snapshot = { revision: String(BigInt(body.revision) + 1n), value: body.value, trial: true }
      } else if (path === 'ton/risk') {
        mock.risk = { revision: '1', value: body.value, history: [{ ...body, revision: '1', at }] }
      } else if (path === 'ton/supply') {
        mock.supply = { items: [{ ...body, at }], stock: { nano: '50000000000', held: '0', cost: '36280000' } }
      } else if (path === 'ton/review') {
        const revision = String(BigInt(body.revision) + 1n)
        mock.review = { revision, items: [{ ...body, at, revision }, ...mock.review.items] }
      } else if (path === 'ton/status') {
        return route.fulfill({ json: { status: 'ok', available: true, price: '295000.000000001', received_at: at } })
      }
    }
    if (path === 'ton/settings') return route.fulfill({ json: mock.snapshot })
    if (path === 'ton/risk') return route.fulfill({ json: mock.risk })
    if (path === 'ton/supply') return route.fulfill({ json: mock.supply })
    if (path === 'ton/review') return route.fulfill({ json: mock.review })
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
  await expect(page.locator('main')).toContainText('۲٬۲۲۲ تومان')
  await page.getByText('جزئیات تامین کارمزد شبکه').click()
  await expect(page.getByText('۲۲ تومان', { exact: true })).toBeVisible()
  await fits(page)
  await button(page, 'بازگشت').click()
  await button(page, 'واریزهای TON').click()
  await page.getByLabel('وضعیت', { exact: true }).selectOption('review')
  await expect(page.locator('article')).toContainText('مقدار فرق داره')
  expect(mock.calls.at(-1)?.searchParams.get('state')).toBe('review')
  await button(page, 'جزئیات').click()
  await expect(page.locator('main')).toContainText('0.999999999 TON')
  await expect(page.locator('main')).toContainText('0.000000001 TON')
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
  await approve(page)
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
  await approve(page)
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
  await expect(button(page, 'حدود ریسک')).toHaveCount(0)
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

test('owner adjusts risk caps after reviewing units and checks the simulated sample', async ({ page }) => {
  const mock = await setup(page)
  await settings(page)
  await button(page, 'حدود ریسک').click()
  await expect(page.getByLabel('عمر پیشنهاد خرید TON')).toHaveValue('5')
  await expect(page.getByLabel('فاصله خرید و فروش تتر')).toBeDisabled()
  await expect(page.getByText('داده نداریم')).toBeVisible()
  await expect(page.getByLabel('لغزش تبدیل')).toHaveValue('0.5')
  await button(page, 'نرخ کهنه').click()
  await expect(page.getByText(/بررسی متوقف شد/)).toContainText('عمر پیشنهاد خرید TON')
  await button(page, 'جهش قیمت').click()
  await expect(page.getByText(/بررسی متوقف شد/)).toContainText('جهش قیمت')
  await page.getByLabel('لغزش تبدیل').fill('0.5001')
  await button(page, 'مرور تغییرات').click()
  await expect(page.getByRole('alert')).toContainText('اصلاح')
  await page.getByLabel('لغزش تبدیل').fill('۰٫۳۴۵۶')
  await page.getByLabel('عمر پیشنهاد خرید TON').fill('۴٫۹۸۷')
  await page.getByLabel('دلیل تغییر').fill('آزمون محدودیت نرخ')
  await fits(page)
  await button(page, 'مرور تغییرات').click()
  await expect(page.getByRole('dialog')).toContainText('0.3456')
  expect(mock.writes).toHaveLength(0)
  await page.setViewportSize({ width: 360, height: 785 })
  await fits(page)
  await button(page, 'تایید و ذخیره').click()
  await approve(page)
  await expect(page.getByRole('status')).toContainText('ذخیره شدن')
  expect(mock.writes).toEqual([{ revision: '0', reason: 'آزمون محدودیت نرخ', confirmed: true, value: {
    max_age_ms: '4987', skew_ms: '1000', timeout_ms: '3000', spread_bps: '50', jump_bps: '200', slippage_pips: '3456',
  } }])
  await page.locator('main summary').click()
  await expect(page.locator('details')).toContainText('آزمون محدودیت نرخ')
  await fits(page)
})

test('manual supply requires a unique reference and explicit confirmation, with fee breakdown', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./#ton')
  await button(page, 'ثبت تامین TON').click()
  await expect(page.getByLabel('شناسه یکتای سند')).toBeVisible()
  await fits(page)
  await page.setViewportSize({ width: 360, height: 785 })
  for (const [label, value] of [
    ['شناسه یکتای سند', 'SUP-4028'], ['مقدار خالص دریافتی', '۴۰'], ['مقدار تتر خریداری', '۱۰۰'],
    ['مبلغ خرید تتر', '29100000'], ['نرخ مرجع هر تتر', '290000'], ['کارمزد معامله', '72750'],
    ['هزینه برداشت', '100000'], ['معادل هزینه تبدیل', '7250'], ['دلیل ثبت', 'تامین نمونه'],
  ]) await page.getByLabel(label).fill(value)
  await expect(page.getByRole('main')).toContainText('۱٬۰۰۰ تومان بیشتر')
  await expect(page.getByRole('main')).toContainText('۷۲۵٬۶۰۰ تومان')
  await fits(page)
  await button(page, 'مرور سند').click()
  await expect(page.getByRole('dialog')).toContainText('۲۹٬۲۸۰٬۰۰۰ تومان')
  await fits(page)
  expect(mock.writes).toHaveLength(0)
  await button(page, 'تایید و ثبت سند').click()
  await approve(page)
  await expect(page.getByRole('status')).toContainText('سند ثبت شد')
  expect(mock.writes).toEqual([{ method: 'usdt', other_toman: '0', source: 'SUP-4028', confirmed: true, reason: 'تامین نمونه',
    nano: '40000000000', usdt_micro: '100000000', purchase_toman: '29100000', reference_toman: '290000',
    trade_toman: '72750', withdrawal_toman: '100000', conversion_toman: '7250' }])
  await page.getByLabel('شناسه یکتای سند').fill('sup-4028')
  await button(page, 'مرور سند').click()
  await expect(page.getByRole('alert')).toContainText('قبلا ثبت شده')
  expect(mock.writes).toHaveLength(1)
  await page.locator('main summary').click()
  await expect(page.locator('details')).toContainText('۷۳۲٬۰۰۰ تومان')
  await fits(page)
})

test('direct TON supply has no conversion and falls back to a new challenge after cancellation', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./#ton')
  await button(page, 'ثبت تامین TON').click()
  await page.getByLabel('روش تهیه').selectOption('ton')
  await expect(page.getByLabel('مقدار تتر خریداری')).toHaveCount(0)
  for (const [label, value] of [
    ['شناسه یکتای سند', 'SUP-TON'], ['مقدار خالص دریافتی', '۲'], ['مبلغ خرید تون', '۱۰۰۰۰۰۰'],
    ['کارمزد معامله', '۵۰۰'], ['هزینه برداشت', '۰'], ['سایر هزینه‌ها', '۱۰'], ['دلیل ثبت', 'آزمون خرید مستقیم'],
  ]) await page.getByLabel(label).fill(value)
  await button(page, 'مرور سند').click()
  await expect(page.getByRole('dialog')).toContainText('۱٬۰۰۰٬۵۱۰ تومان')
  await button(page, 'تایید و ثبت سند').click()
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  await page.getByRole('dialog').getByRole('button', { name: 'انصراف' }).click()
  await expect(page.getByLabel('رمز حساب مالک')).toHaveCount(0)
  expect(mock.writes).toEqual([])
  await button(page, 'مرور سند').click()
  await button(page, 'تایید و ثبت سند').click()
  await approve(page)
  await expect(page.getByRole('status')).toContainText('سند ثبت شد')
  expect(mock.writes).toMatchObject([{ method: 'ton', nano: '2000000000', usdt_micro: '0', reference_toman: '0',
    conversion_toman: '0', other_toman: '10' }])
  expect(mock.calls.filter(url => url.pathname.endsWith('/supply/challenge'))).toHaveLength(2)
})

test('open reservation blocks supply and refreshing the balances only reads', async ({ page }) => {
  const mock = await setup(page)
  mock.supply.stock.held = '1000000000'
  await page.goto('./#ton')
  await button(page, 'ثبت تامین TON').click()
  await expect(page.getByLabel('شناسه یکتای سند')).toBeDisabled()
  await expect(button(page, 'مرور سند')).toHaveCount(0)
  mock.supply.stock.held = '0'
  await button(page, 'دریافت آخرین وضعیت').click()
  await expect(page.getByLabel('شناسه یکتای سند')).toBeEnabled()
  expect(mock.writes).toHaveLength(0)
})

test('review records evidence and version, rejects stale changes, never writes credit', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./#ton')
  await button(page, 'واریزهای TON').click()
  await button(page, 'جزئیات').click()
  await expect(page.getByLabel('وضعیت پرونده')).toHaveValue('pending')
  expect(mock.calls.at(-1)?.searchParams.get('tx')).toBe(deposit.tx)
  await fits(page)
  await page.setViewportSize({ width: 360, height: 785 })
  await page.getByLabel('مرجع مدرک').fill('ID')
  await button(page, 'مرور نتیجه').click()
  await expect(page.getByRole('alert')).toContainText('مرجع')
  await page.getByLabel('مرجع مدرک').fill('CASE-023')
  await page.getByLabel('دلیل تصمیم').fill('مدرک ناقصه')
  await button(page, 'مرور نتیجه').click()
  await expect(page.getByRole('dialog')).toContainText('تسویه، برگشت وجه و تغییر اعتبار انجام نمی‌شه')
  await fits(page)
  expect(mock.writes).toHaveLength(0)
  await button(page, 'تایید و ثبت نتیجه').click()
  await expect(page.getByRole('status')).toContainText('هیچ مبلغی تغییر نکرد')
  expect(mock.writes).toEqual([{ tx: deposit.tx, decision: 'pending', evidence: 'CASE-023', reason: 'مدرک ناقصه',
    revision: '0', confirmed: true }])
  await page.getByLabel('وضعیت پرونده').selectOption('rejected')
  await page.getByLabel('مرجع مدرک').fill('CASE-024')
  await page.getByLabel('دلیل تصمیم').fill('شناسه فرق داره')
  mock.status = 409
  await button(page, 'مرور نتیجه').click()
  await button(page, 'تایید و ثبت نتیجه').click()
  await expect(page.getByRole('alert')).toContainText('نسخه تغییر کرده')
  await expect(button(page, 'مرور نتیجه')).toHaveCount(0)
  await button(page, 'دریافت آخرین وضعیت').click()
  await expect(page.locator('main')).toContainText('CASE-023')
  expect(mock.writes[1]).toMatchObject({ decision: 'rejected', revision: '1', tx: deposit.tx })
  expect(mock.writes).toHaveLength(2)
  expect(mock.calls.every(url => url.pathname === '/api/session' || url.pathname.startsWith('/api/ton/'))).toBe(true)
  await fits(page)
})

const candidate = '0Q' + 'b'.repeat(46)
const previous = { id: 'first', role: 'receive' as const, address: '0Q' + 'c'.repeat(46), version: '1', checked_at: at,
  cursor: '9223372036854775807', error: true, open: '1', late: '1' }
const active = { ...previous, id: 'second', address: '0Q' + 'a'.repeat(46), version: '2', error: false, open: '2' }
async function wallets(page: Page) {
  const api = await setup(page), proof = verifier()
  const data: Wallets = { revision: '2', network: 'testnet', blocked: true, reserved: '100000001', unknown: '1',
    signer_ready: false, receive: active, sale: null, history: [{ role: active.role, previous: previous.address,
      address: active.address, revision: '2', at, reason: 'جایگزینی کیف' }], previous: [previous] }
  const proposal: Proposal = { id, revision: '2', role: 'receive', address: candidate, previous: active.address,
    challenge: 'proof-for-' + id, expires_at: new Date(Date.now() + 300000).toISOString(), verified: false,
    reason: 'جایگزینی کیف' }
  await page.route('**/api/ton/wallets**', route => {
    const request = route.request(), url = new URL(request.url())
    const path = url.pathname.slice('/api/ton/wallets'.length)
    if (request.method() === 'POST') {
      expect(request.headers()['x-csrf-token']).toEqual(api.state.csrf)
      if (path === '/confirm/challenge') return proof.start(route)
      api.writes.push(proof.read(route, path === '/confirm'))
      if (api.status !== 200) return route.fulfill({ status: api.status, json: {} })
      if (path === '/prepare') return route.fulfill({ json: proposal })
      if (path === '/confirm') return route.fulfill({ json: { ...data, revision: '3',
        receive: { ...active, version: '3', address: candidate } } })
    }
    if (!path) return route.fulfill({ json: data })
    if (path === '/proposal/' + id) return route.fulfill({ json: proposal })
    if (path === '/first/invoices' && url.searchParams.get('page') === '1') {
      return route.fulfill({ json: { items: [{ id, expires_at: at, nano: '100000001', state: 'review' }], more: false } })
    }
    return route.fulfill({ status: 404 })
  })
  await settings(page)
  await button(page, 'اتصال سرویس‌ها').click()
  await button(page, 'کیف‌های TON').click()
  return { api, data, proposal }
}
async function propose(page: Page) {
  await button(page, 'بررسی آدرس تازه').click()
  await page.getByLabel('آدرس عمومی تازه').fill(candidate)
  await page.getByLabel('دلیل تغییر').selectOption({ label: 'جایگزینی کیف' })
  await button(page, 'درخواست بررسی مالکیت').click()
}

test('wallets separate networks and roles, surface previous invoice and history without writes', async ({ page }) => {
  const { api, data } = await wallets(page)
  await expect(page.getByText(active.address)).toBeVisible()
  await page.setViewportSize({ width: 360, height: 785 })
  await button(page, 'فروش').click()
  await expect(button(page, 'بررسی کیف فروش')).toBeDisabled()
  await expect(page.locator('main')).toContainText('0.100000001 TON')
  await expect(page.locator('main')).toContainText('دوباره نفرستین')
  await fits(page)
  await button(page, 'آدرس‌های قبلی').click()
  await expect(page.locator('main')).toContainText(previous.cursor)
  await expect(page.locator('main')).toContainText('وضعیت زنده این آدرس رو نداریم')
  await button(page, 'دیدن فاکتورها').click()
  await expect(page.locator('article')).toContainText(id)
  await expect(page.locator('article')).toContainText('نیاز به بررسی')
  await page.locator('summary').filter({ hasText: 'کیف دریافت' }).click()
  await expect(page.locator('details')).toContainText(active.address)
  await fits(page)
  data.network = 'production'
  await button(page, 'دریافت').click()
  await button(page, 'دریافت آخرین وضعیت').click()
  await expect(page.locator('main')).toContainText('شبکه اصلی · فقط نمایش')
  await expect(button(page, 'بررسی آدرس تازه')).toHaveCount(0)
  await button(page, 'فروش').click()
  await expect(button(page, 'بررسی کیف فروش')).toHaveCount(0)
  expect(api.writes).toEqual([])
})

test('wallet owner must prove control offline before confirming one immutable change', async ({ page }) => {
  const { api, proposal } = await wallets(page)
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'])
  await button(page, 'کپی آدرس عمومی').click()
  await expect(page.getByText('کپی شد.')).toBeVisible()
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(active.address)
  await button(page, 'بررسی آدرس تازه').click()
  await page.getByLabel('آدرس عمومی تازه').fill('EQ' + 'x'.repeat(46))
  await button(page, 'درخواست بررسی مالکیت').click()
  await expect(page.getByRole('alert')).toContainText('شبکه آزمایشی')
  await button(page, 'فعلا منصرف شدم').click()
  expect(api.writes).toEqual([])
  await propose(page)
  const confirm = button(page, 'تایید تغییر برای درخواست‌های تازه')
  await expect(confirm).toBeDisabled()
  await expect(page.locator('main input')).toHaveCount(0)
  await expect(page.locator('main')).toContainText('فاکتورهای باز (2)')
  await button(page, 'کپی متن بررسی مالکیت').click()
  await expect(page.getByText('کپی شد.')).toBeVisible()
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(proposal.challenge)
  await page.setViewportSize({ width: 360, height: 785 })
  await fits(page)
  proposal.verified = true
  await button(page, 'بررسی نتیجه تایید').click()
  await expect(confirm).toBeEnabled()
  expect(api.writes).toEqual([{ address: candidate, revision: '2', role: 'receive', reason: 'جایگزینی کیف' }])
  await confirm.click({ clickCount: 2 })
  await approve(page)
  await expect(page.locator('main')).toContainText('کیف ثبت شد')
  await expect(page.getByText(candidate)).toBeVisible()
  expect(api.writes.slice(1)).toEqual([{ id, reason: 'جایگزینی کیف', revision: '2', confirmed: true }])
})

test('wallet proof mismatch, expiry and stale confirmation all require a fresh read', async ({ page }) => {
  const { api, proposal } = await wallets(page)
  await propose(page)
  await expect(button(page, 'بررسی نتیجه تایید')).toBeEnabled()
  proposal.verified = true
  proposal.revision = '4'
  await button(page, 'بررسی نتیجه تایید').click()
  await expect(page.getByRole('alert')).toContainText('نمی‌خونه')
  await button(page, 'دریافت آخرین وضعیت').click()
  proposal.revision = '2'
  const deadline = proposal.expires_at
  proposal.expires_at = '2000-01-01T00:00:00Z'
  await propose(page)
  await expect(page.locator('main')).toContainText('مهلت این درخواست تموم شد')
  await button(page, 'دریافت آخرین وضعیت').click()
  proposal.expires_at = deadline
  await propose(page)
  const confirm = button(page, 'تایید تغییر برای درخواست‌های تازه')
  await expect(confirm).toBeEnabled()
  api.status = 409
  await confirm.click()
  await approve(page)
  await expect(page.getByRole('alert')).toContainText('آخرین وضعیت')
  await expect(confirm).toHaveCount(0)
  await button(page, 'دریافت آخرین وضعیت').click()
  await expect(page.getByText(active.address)).toBeVisible()
  expect(api.writes.filter(item => item.confirmed)).toHaveLength(1)
})

test('sale proof is separate, canceling never confirms, and an uncertain write cannot be retried', async ({ page }) => {
  const { api, data, proposal } = await wallets(page)
  data.blocked = false
  data.reserved = data.unknown = '0'
  proposal.role = 'sale'
  proposal.previous = null
  proposal.reason = 'ثبت اولین کیف'
  await button(page, 'فروش').click()
  await button(page, 'دریافت آخرین وضعیت').click()
  await button(page, 'بررسی کیف فروش').click()
  const input = page.getByLabel('آدرس عمومی تازه')
  await input.fill(active.address)
  await button(page, 'درخواست بررسی مالکیت').click()
  await expect(page.getByRole('alert')).toContainText('آدرس دو کیف باید جدا باشه')
  expect(api.writes).toHaveLength(0)
  await input.fill(candidate)
  await page.getByLabel('دلیل تغییر').selectOption({ label: proposal.reason })
  await button(page, 'درخواست بررسی مالکیت').click()
  const confirm = button(page, 'تایید تغییر برای درخواست‌های تازه')
  await expect(confirm).toBeDisabled()
  await expect(page.locator('main')).toContainText('امضاکننده جدا')
  await button(page, 'فعلا منصرف شدم').click()
  expect(api.writes).toEqual([{ role: 'sale', address: candidate, revision: '2', reason: proposal.reason }])
  await button(page, 'دریافت').click()
  Object.assign(proposal, { role: 'receive', previous: active.address, reason: 'جایگزینی کیف', verified: true })
  await propose(page)
  await expect(confirm).toBeEnabled()
  api.status = 503
  await confirm.click()
  await approve(page)
  await expect(page.getByRole('alert')).toContainText('نتیجه ثبت مشخص نیست')
  await expect(confirm).toHaveCount(0)
  expect(api.writes.filter(item => item.confirmed)).toHaveLength(1)
})
