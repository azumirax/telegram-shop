import { expect, test, type Page } from '@playwright/test'
import type { ProviderName, ProviderState } from '../src/providers'
import { owner } from './fixture'

const button = (page: Page, title: string) => page.getByRole('button', { name: title, exact: true })
async function panel(page: Page, name: ProviderName) {
  const session = owner()
  const stored: ProviderState = {
    selected_environment: name === 'gateway' ? 'sandbox' : null, config_revision: 4,
    limits_ready: true, encryption_ready: true, production_allowed: false,
    name, revision: 5, enabled: false, configured: false, available: name === 'sms', healthy: false, can_enable: false,
    connected: false, template_count: null, return_configured: false, webhook_configured: false,
    sms: name === 'sms' ? { template_id: null, parameter: 'CODE', ttl_seconds: 120, resend_seconds: 60,
      max_attempts: 5, hourly_limit: 5 } : null,
    gateway: name === 'gateway' ? { merchant: '', environment: 'sandbox', callback_url: '', return_url: '' } : null,
    last_test_at: null, last_test_result: null, last_operation_at: null, last_operation_result: null,
    last_error: null, history: [], templates: [], suggestion: null,
  }
  const mock = { stored, calls: [] as string[], keys: [] as boolean[], status: 0,
    rotated: [] as [boolean, boolean][], result: '' }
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
        expect(payload.reason).toBe('')
        expect(Object.keys(payload).sort()).toEqual(['confirmed', 'reason', 'revision'])
        stored.last_test_at = '2026-12-25T09:30:00Z'
        stored.last_test_result = mock.result || (stored.gateway || stored.sms?.template_id ? 'ok' : 'template_missing')
        stored.connected = stored.last_test_result === 'ok' || stored.last_test_result.startsWith('template_')
        stored.healthy = stored.last_test_result === 'ok'
        stored.can_enable = stored.healthy && (!!stored.sms || stored.return_configured && stored.webhook_configured)
        if (stored.gateway && stored.healthy) stored.gateway.merchant = 'acct_example'
        if (stored.sms && stored.connected) {
          stored.template_count = 3
          if (!mock.result) {
            stored.suggestion = { id: 777, parameters: ['OTP'] }
            stored.templates = [stored.suggestion]
          }
        }
      } else {
        mock.calls.push('save')
        expect(typeof payload.api_key).toBe('string')
        mock.keys.push(!!payload.api_key)
        stored.configured ||= !!payload.api_key
        if (stored.gateway) {
          expect(payload.gateway).toEqual({ merchant: stored.gateway.merchant, environment: 'sandbox' })
          expect(typeof payload.return_secret).toBe('string')
          expect(typeof payload.webhook_secret).toBe('string')
          mock.rotated.push([!!payload.return_secret, !!payload.webhook_secret])
          stored.available = stored.configured
          stored.return_configured ||= !!payload.return_secret
          stored.webhook_configured ||= !!payload.webhook_secret
        } else {
          expect(payload.return_secret).toBeUndefined()
          expect(payload.webhook_secret).toBeUndefined()
        }
        if (payload.api_key || payload.return_secret || payload.webhook_secret ||
            payload.sms?.template_id !== stored.sms?.template_id || payload.sms?.parameter !== stored.sms?.parameter) {
          expect(payload.enabled).toBe(false)
          stored.can_enable = stored.connected = stored.healthy = false
          stored.last_test_at = stored.last_test_result = stored.template_count = null
        }
        stored.sms = payload.sms
        stored.enabled = payload.enabled
        stored.suggestion = null
        stored.templates = []
      }
      stored.history.unshift({ environment: stored.selected_environment, revision: stored.revision, reason: payload.reason, enabled: stored.enabled,
        key_changed: !!payload.api_key, at: '2026-12-25T09:30:00Z', test_result: stored.last_test_result })
    }
    return route.fulfill({ json: stored })
  })
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, name === 'sms' ? 'سرویس پیامک' : 'سرویس پرداخت').click()
  return mock
}

const why = (page: Page) => page.getByLabel('دلیل تغییر')
async function save(page: Page) {
  await why(page).fill('تنظیم سرویس آزمایشی')
  await button(page, 'مرور و ذخیره').click()
  await button(page, 'تایید و ذخیره').dblclick()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
}
async function check(page: Page) {
  await expect(why(page)).toHaveCount(0)
  await button(page, 'بررسی اتصال').click()
  await expect(page.getByRole('dialog')).not.toContainText('دلیل تغییر')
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
  await expect(page.getByRole('status')).toContainText('اتصال برقرار است. پیامکی ارسال نشد.')
  await expect(page.locator('.detail').getByText('قالب پیامک را انتخاب کنید.')).toBeVisible()
  await expect(page.locator('.detail').filter({ hasText: 'تعداد قالب‌ها' })).toContainText('۳')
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
  await expect(why(page)).toHaveValue('')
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

test('gateway enables only after testing the saved sandbox credentials and preserves blank values', async ({ page }) => {
  const mock = await panel(page, 'gateway')
  const key = page.getByLabel('کلید مخفی آزمایشی')
  const redirect = page.getByLabel('راز بازگشت مشتری')
  const webhook = page.getByLabel('راز وب‌هوک')
  const merchant = page.getByLabel('شناسه حساب پذیرنده')
  const enabled = page.getByRole('checkbox')
  const submit = button(page, 'مرور و ذخیره')
  const checkAccount = async () => {
    await button(page, 'بررسی اتصال').click()
    await expect(page.getByRole('dialog')).toContainText('پرداختی ساخته نمی‌شود')
    await button(page, 'تایید آزمون').click()
  }
  await expect(button(page, 'بررسی اتصال')).toBeDisabled()
  await expect(enabled).toBeDisabled()
  await expect(merchant).not.toBeEditable()
  await expect(page.getByLabel('محیط')).toBeEnabled()
  await expect(page.locator('input[type=url]')).toHaveCount(0)
  await expect(page.locator('code')).toHaveText(['return', 'webhook'].map(s =>
    new URL(page.url()).origin + '/payments/bezanbecard/' + s))
  await key.fill('sk_live_invalid')
  await why(page).fill('تغییر کلید')
  await expect(page.getByRole('alert')).toContainText('فقط کلید مخفی آزمایشی')
  await expect(submit).toBeDisabled()
  await key.fill('sk_test_sample')
  await save(page)
  await expect(key).toHaveValue('')
  expect(mock.stored.sms).toBeNull()
  expect(mock.stored.enabled).toBe(false)
  await checkAccount()
  await expect(page.getByRole('status')).toContainText('پرداختی ساخته نشد')
  await expect(merchant).toHaveValue('acct_example')
  await expect(enabled).toBeDisabled()
  await page.setViewportSize({ width: 360, height: 770 })
  await redirect.fill('rds_demo')
  await webhook.fill('whsec_demo')
  await why(page).fill('آزمون rds_demo')
  await expect(submit).toBeDisabled()
  await expect(page.getByRole('alert')).toContainText('اطلاعات خصوصی')
  await why(page).fill('تنظیم رازها')
  await submit.click()
  await expect(page.getByRole('dialog')).not.toContainText(/sk_test_sample|rds_demo|whsec_demo/)
  await expect(page.getByRole('dialog')).toContainText('بدون تغییر')
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  for (const field of [key, redirect, webhook]) await expect(field).toHaveValue('')
  await expect(enabled).toBeDisabled()
  await checkAccount()
  await expect(enabled).toBeEnabled()
  await enabled.check()
  await expect(why(page)).toHaveValue('')
  await save(page)
  await expect(enabled).toBeChecked()
  await webhook.fill('whsec_replacement')
  await expect(enabled).not.toBeChecked()
  await expect(enabled).toBeDisabled()
  await save(page)
  await expect(enabled).toBeDisabled()
  await expect(page.locator('details')).not.toContainText(/sk_test_sample|rds_demo|whsec_demo|whsec_replacement/)
  expect(mock.calls).toEqual(['save', 'test', 'save', 'test', 'save', 'save'])
  expect(mock.keys).toEqual([true, false, false, false])
  expect(mock.rotated).toEqual([[false, false], [true, true], [false, false], [false, true]])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('failed sandbox account check blocks activation and does not echo unknown results', async ({ page }) => {
  const mock = await panel(page, 'gateway')
  await page.getByLabel('کلید مخفی آزمایشی').fill('sk_test_example')
  await page.getByLabel('راز بازگشت مشتری').fill('rds_example')
  await page.getByLabel('راز وب‌هوک').fill('whsec_example')
  await save(page)
  mock.result = 'untrusted-result'
  await button(page, 'بررسی اتصال').click()
  await button(page, 'تایید آزمون').click()
  await expect(page.getByRole('alert')).toContainText('نتیجه نامشخص است')
  await expect(page.locator('body')).not.toContainText(mock.result)
  await expect(page.getByRole('checkbox')).toBeDisabled()
  await expect(button(page, 'بررسی اتصال')).toBeEnabled()
})

test('an unapproved SMS template keeps activation off despite successful API access', async ({ page }) => {
  const mock = await panel(page, 'sms')
  mock.result = 'template_pending'
  await page.locator('input[type=password]').fill('DEMO__TEST')
  await page.getByLabel('شناسه قالب پیامک').fill('777')
  await save(page)
  await check(page)
  await expect(page.getByRole('status')).toContainText('پیامکی ارسال نشد')
  await expect(page.locator('.detail').getByText('قالب در انتظار تایید است.')).toBeVisible()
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

test('gateway mode is a draft until explicit save, keeps secrets separate and blocks real activation', async ({ page }) => {
  const mock = await panel(page, 'gateway')
  const mode = page.getByRole('combobox', { name: 'محیط' }), key = page.locator('#api_key')
  await expect(mode).toHaveValue('sandbox')
  const production: ProviderState = { ...structuredClone(mock.stored), configured: true, available: true,
    gateway: { ...mock.stored.gateway!, environment: 'production', merchant: 'acct_example' },
    return_configured: true, webhook_configured: true, connected: true, healthy: true, can_enable: false }
  let writes = 0
  await page.route('**/api/providers/gateway*', async route => {
    const req = route.request()
    if (req.method() === 'POST') {
      expect(req.postDataJSON()).toEqual({
        revision: 5, confirmed: true, reason: 'تنظیم سرویس آزمایشی', enabled: false, sms: null,
        gateway: { merchant: 'acct_example', environment: 'production' }, api_key: '', webhook_secret: '', return_secret: '',
      })
      writes++
      production.revision++
      production.selected_environment = 'production'
    } else if (new URL(req.url()).search !== '?environment=production') return route.fallback()
    return route.fulfill({ json: production })
  })
  await key.fill('sk_test_example')
  await expect(mode).toBeDisabled()
  await button(page, 'انصراف').click()
  await mode.selectOption('production')
  await expect(page.locator('#mode-hint')).toContainText('درگاه خاموش می‌ماند')
  await expect(key).toHaveValue('')
  await expect(button(page, 'بررسی اتصال')).toBeDisabled()
  await key.fill('sk_test_example')
  await expect(page.getByRole('alert')).toContainText('کلید مخفی محیط عملیاتی')
  await expect(button(page, 'مرور و ذخیره')).toBeDisabled()
  await button(page, 'انصراف').click()
  await expect(mode).toHaveValue('sandbox')
  await expect(key).toHaveValue('')
  expect(writes).toBe(0)
  await mode.selectOption('production')
  await save(page)
  await expect(mode).toHaveValue('production')
  await expect(button(page, 'بررسی اتصال')).toBeEnabled()
  await expect(page.getByRole('checkbox')).toBeDisabled()
  await expect(page.locator('#enable-hint')).toContainText('بسته است')
  expect(writes).toBe(1)
  expect(mock.calls).toEqual([])
})

test('disabled action explains prerequisites by keyboard and tap, toast fades without losing hint', async ({ page }) => {
  const mock = await panel(page, 'sms')
  await page.setViewportSize({ width: 360, height: 800 })
  const hint = page.locator('#test-hint'), whyDisabled = page.locator('.why[aria-describedby=test-hint]')
  await expect(button(page, 'بررسی اتصال')).toBeDisabled()
  await expect(hint).toContainText('ابتدا کلید را وارد')
  await whyDisabled.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('status')).toHaveText(await hint.innerText())
  await whyDisabled.click()
  await expect(page.getByRole('status')).toHaveCount(0, { timeout: 6500 })
  await expect(hint).toBeVisible()
  expect(mock.calls).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('rejected key rotation never becomes a disable-only write and clears the reason', async ({ page }) => {
  const mock = await panel(page, 'sms')
  const key = page.locator('#api_key')
  await expect(key).toBeVisible()
  Object.assign(mock.stored, { enabled: true, configured: true, connected: true, can_enable: true, healthy: true, last_test_result: 'ok' })
  mock.stored.sms!.template_id = 123
  await button(page, 'نام فروشگاه').click()
  await button(page, 'سرویس پیامک').click()
  await expect(page.getByRole('checkbox')).toBeChecked()
  await key.fill('DEMO__TEST')
  await why(page).fill('تعویض محرمانه')
  await expect(page.getByRole('checkbox')).not.toBeChecked()
  mock.status = 422
  await button(page, 'مرور و ذخیره').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('alert')).toBeVisible()
  await expect(key).toHaveValue('')
  await expect(why(page)).toHaveCount(0)
  await expect(page.getByRole('checkbox')).toBeChecked()
  await expect(button(page, 'مرور و ذخیره')).toBeDisabled()
  await expect(button(page, 'بررسی اتصال')).toBeEnabled()
})

test('restricted sandbox key can be saved with both signing secrets and a missing scope stays blocked', async ({ page }) => {
  const mock = await panel(page, 'gateway')
  const key = page.getByLabel('کلید مخفی آزمایشی')
  await key.fill('pk_test_example')
  await why(page).fill('تنظیم سرویس آزمایشی')
  await expect(button(page, 'مرور و ذخیره')).toBeDisabled()
  await key.fill('rk_test_example')
  await page.getByLabel('راز بازگشت مشتری').fill('rds_example')
  await page.getByLabel('راز وب‌هوک').fill('whsec_example')
  await save(page)
  expect(mock.keys).toEqual([true])
  expect(mock.rotated).toEqual([[true, true]])
  await expect(key).toHaveValue('')
  await expect(page.locator('body')).not.toContainText(/rk_test_example|rds_example|whsec_example/)
  mock.result = 'forbidden'
  await button(page, 'بررسی اتصال').click()
  await button(page, 'تایید آزمون').click()
  await expect(page.getByRole('alert')).toContainText('مجوز اتصال کافی نیست')
  await expect(page.getByRole('checkbox')).toBeDisabled()
  expect(mock.calls).toEqual(['save', 'test'])
})
