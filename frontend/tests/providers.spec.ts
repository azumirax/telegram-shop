import { expect, test, type Page } from '@playwright/test'
import type { ProviderName, ProviderState } from '../src/providers'
import { owner } from './fixture'

const button = (page: Page, title: string) => page.getByRole('button', { name: title, exact: true })
async function panel(page: Page, name: ProviderName) {
  const session = owner()
  const stored: ProviderState = {
    name, revision: 5, enabled: false, configured: false, available: name === 'sms', healthy: false, can_enable: false,
    sms: name === 'sms' ? { template_id: null, parameter: 'CODE', ttl_seconds: 120, resend_seconds: 60,
      max_attempts: 5, hourly_limit: 5 } : null,
    gateway: name === 'gateway' ? { merchant: '', environment: 'sandbox', callback_url: '', return_url: '' } : null,
    last_test_at: null, last_test_result: null, last_operation_at: null, last_operation_result: null,
    last_error: null, history: [], templates: [], suggestion: null,
  }
  const mock = { stored, calls: [] as string[], keys: [] as boolean[], status: 0 }
  await page.route('**/api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/api/session') return route.fulfill({ json: session })
    if (!path.startsWith('/api/providers/' + name)) return route.fulfill({ status: 404 })
    if (req.method() === 'POST') {
      const payload = req.postDataJSON()
      expect(req.headers()['x-csrf-token']).toBe(session.csrf)
      expect(payload.confirmed).toBe(true)
      expect(payload.revision).toBe(stored.revision)
      if (mock.status) return route.fulfill({ status: mock.status, json: { detail: 'private' } })
      stored.revision++
      if (path.endsWith('/test')) {
        mock.calls.push('test')
        expect(Object.keys(payload).sort()).toEqual(['confirmed', 'reason', 'revision'])
        stored.last_test_at = '2026-12-25T09:30:00Z'
        stored.last_test_result = stored.gateway || stored.sms?.template_id ? 'ok' : 'template_missing'
        stored.healthy = stored.last_test_result === 'ok'
        stored.can_enable = !!stored.sms && stored.healthy
        stored.suggestion = { id: 777, parameters: ['OTP'] }
        stored.templates = [stored.suggestion]
      } else {
        mock.calls.push('save')
        expect(typeof payload.api_key).toBe('string')
        mock.keys.push(!!payload.api_key)
        stored.configured ||= !!payload.api_key
        if (stored.gateway) stored.available = stored.configured
        stored.sms = payload.sms
        stored.gateway = payload.gateway
        stored.enabled = payload.enabled
        stored.suggestion = null
        stored.templates = []
      }
      stored.history.unshift({ revision: stored.revision, reason: payload.reason, enabled: stored.enabled,
        key_changed: !!payload.api_key, at: '2026-12-25T09:30:00Z', test_result: stored.last_test_result })
    }
    return route.fulfill({ json: stored })
  })
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, name === 'sms' ? 'سرویس پیامک' : 'سرویس پرداخت').click()
  return mock
}

const why = (page: Page) => page.getByLabel('دلیل تغییر یا آزمون')
async function save(page: Page) {
  await why(page).fill('تنظیم سرویس آزمایشی')
  await button(page, 'مرور و ذخیره').click()
  await button(page, 'تایید و ذخیره').dblclick()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
}
async function check(page: Page) {
  await expect(why(page)).toHaveValue('')
  await button(page, 'بررسی اتصال').click()
  await expect(page.getByRole('dialog')).toContainText('بررسی اتصال پیامک')
  await expect(page.getByRole('dialog')).toContainText('پیامکی ارسال نمی‌شود')
  await button(page, 'تایید آزمون').dblclick()
}

test('SMS key is write-only, activation requires template selection and a second successful check', async ({ page }) => {
  const mock = await panel(page, 'sms')
  const key = page.locator('input[type=password]')
  await expect(page.getByRole('checkbox')).toBeDisabled()
  await key.fill('FAKE__TEST')
  await why(page).fill('تنظیم سرویس')
  await button(page, 'مرور و ذخیره').click()
  await expect(page.getByRole('dialog')).not.toContainText('FAKE__TEST')
  await button(page, 'تایید و ذخیره').dblclick()
  await expect(key).toHaveValue('')
  await expect(page.getByText('ثبت شده', { exact: true })).toBeVisible()
  await check(page)
  await expect(page.getByRole('alert')).toContainText('قالب پیامک را انتخاب کنید')
  await expect(page.getByLabel('شناسه قالب پیامک')).toHaveValue('')
  await expect(page.getByRole('checkbox')).toBeDisabled()
  await page.setViewportSize({ width: 390, height: 770 })
  await button(page, 'استفاده از این قالب').click()
  await expect(page.getByLabel('نام پارامتر کد')).toHaveValue('OTP')
  await expect(page.getByLabel('شناسه قالب پیامک')).toHaveValue('777')
  await expect(button(page, 'بررسی اتصال')).toBeDisabled()
  await save(page)
  await check(page)
  await expect(page.getByRole('status')).toContainText('موفق بود')
  await page.getByRole('checkbox').check()
  await expect(why(page)).toHaveValue('فعال کردن پیامک')
  await save(page)
  await page.locator('summary').click()
  await expect(page.locator('details')).not.toContainText('FAKE__TEST')
  expect(mock.calls).toEqual(['save', 'test', 'save', 'test', 'save'])
  expect(mock.keys).toEqual([true, false, false])
  expect(mock.stored.enabled).toBe(true)
  await key.fill('REPLACEMENT__TEST')
  await expect(page.getByRole('checkbox')).not.toBeChecked()
  await expect(page.getByRole('checkbox')).toBeDisabled()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('gateway uses its own settings, blocks unsafe callbacks and never attempts a live test', async ({ page }) => {
  const mock = await panel(page, 'gateway')
  await expect(button(page, 'بررسی اتصال')).toBeDisabled()
  await expect(page.getByRole('checkbox')).toBeDisabled()
  await page.getByLabel('نشانی اعلام نتیجه').fill('https://other.example.invalid/redirect')
  await expect(page.getByRole('alert')).toContainText('دامنه همین پنل')
  await page.getByLabel('نشانی اعلام نتیجه').fill('')
  await page.locator('input[type=password]').fill('FAKE__TEST')
  await page.getByLabel('شناسه حساب پذیرنده').fill('demo-only')
  await save(page)
  expect(mock.stored.gateway?.merchant).toBe('demo-only')
  expect(mock.stored.sms).toBeNull()
  expect(mock.stored.enabled).toBe(false)
  await expect(button(page, 'بررسی اتصال')).toBeEnabled()
  await button(page, 'بررسی اتصال').click()
  await expect(page.getByRole('dialog')).toContainText('پرداختی ساخته نمی‌شود')
  await button(page, 'تایید آزمون').click()
  await expect(page.getByRole('status')).toContainText('پرداختی ساخته نشد')
  await expect(page.getByRole('checkbox')).toBeDisabled()
  expect(mock.calls).toEqual(['save', 'test'])
})

test('service revision conflict clears any entered key and prevents blind retries', async ({ page }) => {
  const mock = await panel(page, 'sms')
  const key = page.locator('input[type=password]')
  await key.fill('DEMO__TEST')
  await why(page).fill('تعویض کلید آزمایشی')
  mock.status = 409
  await button(page, 'مرور و ذخیره').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('alert')).toContainText('نسخه تنظیمات تغییر کرده')
  await expect(key).toHaveValue('')
  await expect(button(page, 'مرور و ذخیره')).toBeDisabled()
  await button(page, 'دریافت آخرین نسخه').click()
  await expect(key).toHaveValue('')
  expect(mock.calls).toHaveLength(0)
})
