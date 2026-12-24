import { expect, test, type Page } from '@playwright/test'
import type { Policy } from '../src/business'
import { owner } from './fixture'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const at = '2026-12-24T06:58:00Z'
const customer = { user_id: 12345, verified_at: at, full_at: null, phone_suffix: '0000', created_at: at,
  balance: 400000, remaining: 250000 }
const id = '10000000-1000-4000-8000-100000000000'
const deposit = { id, user_id: customer.user_id, amount: 200000, method: 'card', state: 'review',
  created_at: at, expires_at: at, receipt_message: 18 }
const initial: Policy = { revision: 1, rules: {
  channels: [], support: null, sms: { template_id: null, parameter: 'CODE', ttl_seconds: 120,
    resend_seconds: 60, max_attempts: 5, hourly_limit: 5 },
  phone_limit: 650000, full_limit: 10000000, day_start_minutes: 0, methods: ['manual'],
  minimum: 50000, maximum: 1000000, invoice_minutes: 15, notify_owner: false,
} }

async function setup(page: Page) {
  const mock = { state: owner(), policy: structuredClone(initial), status: 0, detail: '', writes: [] as Record<string, unknown>[],
    requests: [] as URL[] }
  await page.route('**/api/**', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const name = url.pathname.substring(5)
    mock.requests.push(url)
    if (name === 'session') return route.fulfill({ json: mock.state })
    if (req.method() === 'POST') {
      expect(req.headers()['x-csrf-token']).toBe(mock.state.csrf)
      const payload = req.postDataJSON()
      mock.writes.push(payload)
      if (mock.status) return route.fulfill({ status: mock.status, json: { detail: mock.detail } })
      if (name === 'rules') mock.policy = { revision: mock.policy.revision + 1, rules: payload.rules }
      else return route.fulfill({ json: { state: payload.approve === false ? 'rejected' : 'settled' } })
    }
    if (name === 'rules') return route.fulfill({ json: mock.policy })
    const entries = {
      customers: [customer], deposits: [deposit],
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
  await page.getByLabel('کارت به کارت').check()
  await page.getByLabel('دلیل تغییر').fill('آزمون')
  mock.status = 409
  await button(page, 'ذخیره تغییرات').click()
  await button(page, 'تایید و ذخیره').click()
  await expect(page.getByRole('alert')).toContainText('آخرین اطلاعات')
  await expect(button(page, 'ذخیره تغییرات')).toBeDisabled()
  await button(page, 'دریافت آخرین نسخه').click()
  await expect(page.getByLabel('کارت به کارت')).not.toBeChecked()
})

test('card review requires bank verification, blocks duplicate transfers and permits rejection separately', async ({ page }) => {
  const mock = await setup(page)
  await page.goto('./')
  await button(page, 'امور مالی').click()
  await button(page, 'بررسی').click()
  await page.getByLabel('دلیل تغییر').fill('تطبیق بانک')
  await page.getByLabel('شناسه انتقال').fill('۰۰۰۱۲۳')
  await expect(button(page, 'تایید واریز')).toBeDisabled()
  await page.getByRole('checkbox').check()
  await button(page, 'تایید واریز').click()
  await expect(page.getByRole('dialog')).toContainText('000123')
  await page.keyboard.press('Escape')
  expect(mock.writes).toHaveLength(0)
  await button(page, 'تایید واریز').click()
  mock.status = 409
  mock.detail = 'duplicate_transfer'
  await button(page, 'تایید و افزایش موجودی').dblclick()
  await expect(page.getByRole('alert')).toContainText('واریز دیگری')
  expect(mock.writes).toEqual([{ amount: 200000, user_id: customer.user_id, id, transfer: '000123',
    confirmed: true, approve: true, matched: true, reason: 'تطبیق بانک' }])
  await expect(button(page, 'تایید واریز')).toHaveCount(0)
  await button(page, 'بازگشت').click()
  await button(page, 'بررسی').click()
  mock.status = 0
  await page.getByLabel('دلیل تغییر').fill('عدم تطبیق')
  await button(page, 'رد رسید').click()
  await button(page, 'تایید رد رسید').click()
  await expect(page.getByText('رسید رد شد. موجودی تغییر نکرد.')).toBeVisible()
  expect(mock.writes[1]).toMatchObject({ approve: false, matched: false, transfer: null })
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
