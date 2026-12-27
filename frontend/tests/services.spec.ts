import { test, expect, type Page } from '@playwright/test'
import { owner } from './fixture'
import { services, type Snapshot, type Stage } from '../src/services'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const id = '11111111-1111-4111-8111-111111111111'
const at = '2026-12-27T10:15:30Z'
async function fixture(page: Page, trial = true) {
  const session = { ...owner(), services_trial: trial }
  const settings: Snapshot = {
    revision: '4', trial: true, has_key: true, value: {
      enabled: false, provider: 'trial-a', stock: '9007199254740993', min_units: '1', max_units: '1',
      unit_cost: '9999', fee: '100', max_fee_toman: '150', min_profit_toman: '50',
      markup_bps: '500', markup_toman: '0', quote_seconds: '180', timeout_seconds: '5',
    },
  }
  const nonce = btoa(crypto.randomUUID())
  await page.addInitScript(() => {
    navigator.credentials.get = async options => {
      if (options?.publicKey?.userVerification !== 'required') throw new Error('Missing verification')
      const result = Object.create(PublicKeyCredential.prototype)
      result.toJSON = () => ({ type: 'public-key' })
      return result
    }
  })
  const mock = { challenges: [] as Record<string,unknown>[], writes: [] as Record<string,unknown>[], calls: [] as URL[], status: 200, stage: 'unknown' as Stage }
  await page.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url())
    if (url.pathname === '/api/session') return route.fulfill({ json: session })
    if (!url.pathname.startsWith('/api/services/')) return route.fulfill({ status: 404 })
    mock.calls.push(url)
    const path = url.pathname.split('/').at(-1)
    if (req.method() === 'POST') {
      expect(req.headers()['x-csrf-token']).toBe(session.csrf)
      const { proof, ...body } = req.postDataJSON()
      if (path === 'challenge') {
        expect(url.pathname.endsWith('/settings/challenge')).toBe(true)
        expect(proof).toBeUndefined()
        mock.challenges.push(body)
        return route.fulfill({ json: { challenge: nonce, publicKey: { challenge: nonce }, fallback: false, expires_in: 90 } })
      }
      expect(path).toBe('settings')
      expect(body).toEqual(mock.challenges.at(-1))
      expect(proof?.challenge === nonce && proof.assertion?.type === 'public-key').toBe(true)
      mock.writes.push(body)
      if (mock.status !== 200) return route.fulfill({ status: mock.status, json: {} })
      settings.value = body.value
      settings.revision = String(BigInt(settings.revision) + 1n)
    }
    if (path === 'settings') return route.fulfill({ json: settings })
    if (path === 'status') return route.fulfill({ json: { revision: settings.revision, provider: settings.value.provider,
      has_key: true, mode: 'disabled', connected: false } })
    if (path === 'history') return route.fulfill({ json: {
      items: [{ ...settings, by_self: true, reason: 'تغییر ساختگی', at }], more: false,
    } })
    if (path === 'orders') {
      const state = url.searchParams.get('state') ?? mock.stage
      const reason = state === 'failed' ? 'preflight_failed' : 'dispatch'
      const delivered = state === 'delivered'
      const item = { id, at, state, reason, total: '12000', revision: '3', provider: 'trial-a', units: '1',
        cost: delivered ? '9000' : null, fee: delivered ? '1000' : null, profit: delivered ? '2000' : null,
        receipt: delivered ? 'a'.repeat(64) : null, events: [{ state, at, reason }] }
      return route.fulfill({ json: { available: '9007199254740992', committed: '1', more: false, items: [item] } })
    }
    return route.fulfill({ status: 404 })
  })
  return mock
}

async function fits(page: Page) {
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
}
test('trial owner can inspect all services and review a single protected save', async ({ page }) => {
  const mock = await fixture(page)
  await page.goto('./#services')
  const selector = page.getByRole('combobox', { name: 'خدمت', exact: true })
  for (const [service, [name]] of Object.entries(services)) {
    await selector.selectOption(service)
    await expect(page.getByRole('heading', { name: 'تنظیمات آزمایشی ' + name })).toBeVisible()
    await expect(page.getByLabel('موجودی کل')).toHaveValue('9007199254740993')
    if (service === 'gift') await expect(page.getByLabel('حداقل خرید')).toHaveAttribute('readonly')
    await fits(page)
  }
  await page.setViewportSize({ width: 320, height: 780 })
  await fits(page)
  await page.getByLabel('فروش آزمایشی').selectOption({ label: 'روشن' })
  await button(page, 'قیمت‌گذاری و هزینه‌ها').click()
  await page.getByLabel('سود درصدی').fill('۵٫۲۵')
  await fits(page)
  await button(page, 'اتصال و کلیدها').click()
  await page.getByLabel('تامین‌کننده').selectOption('trial-b')
  await page.getByLabel('کلید اتصال').selectOption('replace')
  await page.getByLabel('کلید ساختگی جدید').fill('bad')
  await page.getByLabel('دلیل تغییر').fill('آزمون تغییر مسیر')
  await button(page, 'مرور تغییرها').click()
  await expect(page.getByRole('alert')).toContainText('کلید ساختگی درست نیست')
  const fake = 'trial_' + 'e'.repeat(32)
  await page.getByLabel('کلید ساختگی جدید').fill(fake)
  await button(page, 'مرور تغییرها').click()
  await expect(page.getByRole('dialog')).toContainText('۵٫۲۵')
  await expect(page.getByRole('dialog')).not.toContainText(fake)
  expect(mock.writes).toHaveLength(0)
  await fits(page)
  await button(page, 'تایید تغییرها').click()
  await expect(button(page, 'تایید با کلید عبور')).toBeVisible()
  expect(mock.writes).toHaveLength(0)
  await button(page, 'انصراف').click()
  expect(mock.writes).toHaveLength(0)
  await button(page, 'مرور تغییرها').click()
  await button(page, 'تایید تغییرها').click()
  await button(page, 'تایید با کلید عبور').click()
  await expect(page.getByText('تغییرات ذخیره شد.')).toBeVisible()
  expect(mock.challenges).toHaveLength(2)
  expect(mock.writes).toHaveLength(1)
  expect(mock.writes[0]).toMatchObject({ revision: '4', confirmed: true, api_key: fake,
    value: { enabled: true, markup_bps: '525', stock: '9007199254740993', provider: 'trial-b' } })
  await button(page, 'سابقه تغییرات').click()
  await page.locator('summary').filter({ hasText: 'تغییر ساختگی' }).click()
  await expect(page.getByRole('main')).not.toContainText(fake)
  await fits(page)
})

test('version conflicts and uncertain responses require reload', async ({ page }) => {
  const mock = await fixture(page)
  await page.goto('./#services/premium')
  for (const status of [409, 503]) {
    mock.status = status
    await page.getByLabel('حداکثر خرید').fill('۱۲')
    await page.getByLabel('دلیل تغییر').fill('بررسی دوره‌ها')
    await button(page, 'مرور تغییرها').click()
    await button(page, 'تایید تغییرها').click()
    await button(page, 'تایید با کلید عبور').click()
    await expect(page.getByRole('alert')).toContainText(status === 409 ? 'تنظیمات عوض شده' : 'نتیجه ذخیره مشخص نیست')
    await expect(button(page, 'مرور تغییرها')).toHaveCount(0)
    await button(page, 'گرفتن نسخه تازه').click()
    await expect(page.getByLabel('حداکثر خرید')).toHaveValue('1')
  }
  expect(mock.writes).toHaveLength(2)
})
test('status lookup is read-only and keeps the original order, provider and receipt', async ({ page }) => {
  const mock = await fixture(page)
  await page.goto('./#services/boost/orders')
  await button(page, 'خطاها و عملیات ناموفق').click()
  await page.getByLabel('وضعیت سفارش').selectOption('failed')
  await expect(page.locator('article')).toContainText('قبل از ارسال موفق نبود')
  await page.getByLabel('وضعیت سفارش').selectOption('unknown')
  await expect(page.locator('article')).toContainText('نتیجه نامشخص')
  await fits(page)
  await page.setViewportSize({ width: 320, height: 780 })
  await fits(page)
  await button(page, 'جزئیات').click()
  await expect(page.getByRole('main')).toContainText('اعتبار رو برنگردونین')
  mock.stage = 'delivered'
  await button(page, 'بررسی وضعیت همین سفارش').click()
  await expect(page.getByRole('main')).toContainText('۲٬۰۰۰ تومان')
  await expect(page.getByText('a'.repeat(64))).toBeVisible()
  expect(mock.calls.at(-1)?.searchParams.get('q')).toBe(id)
  await fits(page)
  await button(page, 'برگشت به سفارش‌ها').click()
  await button(page, 'سفارش‌ها').click()
  await page.getByLabel('کد پیگیری').fill(id)
  await button(page, 'جستجو').click()
  await expect(page.locator('article')).toContainText('تحویل شد')
  expect(mock.calls.at(-1)?.searchParams.get('q')).toBe(id)
  expect(mock.writes).toHaveLength(0)
})
test('ordinary owner cannot open trial services with a link', async ({ page }) => {
  const mock = await fixture(page, false)
  await page.goto('./#services')
  await page.getByRole('navigation').getByRole('button', { name: 'تنظیمات فروشگاه' }).click()
  await expect(button(page, 'خدمات تلگرام')).toHaveCount(0)
  expect(mock.calls).toHaveLength(0)
})
