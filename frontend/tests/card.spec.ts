import { expect, test, type Page } from '@playwright/test'
import type { CardSettings } from '../src/card'
import { owner } from './fixture'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const pan = '۴۲۴۲-۴۲۴۲-۴۲۴۲-۴۲۴۲'
const name = 'دارنده نمونه'
const purpose = 'تنظیم مقصد آزمایشی'
async function settings(page: Page) {
  const user = owner()
  const stored: CardSettings = { revision: 6, rules_revision: 8, masked_number: '•••• •••• •••• 1234', masked_holder: 'ن•••',
    minimum: null, maximum: null, enabled: false, configured: true, ready: true, history: [] }
  const mock = { stored, status: 0, writes: [] as Record<string, unknown>[] }
  await page.route('**/api/**', async route => {
    const req = route.request()
    const { pathname, search } = new URL(req.url())
    if (pathname === '/api/session') return route.fulfill({ json: user })
    if (pathname !== '/api/rules' || search !== '?section=card') return route.fulfill({ status: 404 })
    if (req.method() === 'POST') {
      const body = req.postDataJSON()
      mock.writes.push(body)
      expect(req.headers()['x-csrf-token']).toBe(user.csrf)
      if (mock.status) return route.fulfill({ status: mock.status, json: { detail: 'private' } })
      stored.revision++
      stored.rules_revision++
      stored.enabled = body.enabled
      stored.minimum = body.minimum
      stored.maximum = body.maximum
      if (body.number) {
        stored.masked_number = '•••• •••• •••• ' + body.number.slice(-4)
        stored.masked_holder = body.holder[0] + '•••'
      }
      stored.history.unshift({ revision: stored.revision, masked_number: stored.masked_number, masked_holder: stored.masked_holder,
        minimum: body.minimum, maximum: body.maximum, enabled: body.enabled, at: '2026-10-12T09:00:00Z', reason: body.reason })
    }
    return route.fulfill({ json: stored })
  })
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, 'کارت‌به‌کارت').click()
  return mock
}

test('card destination validates replacement, hides secrets and preserves masked history across layout sizes', async ({ page }) => {
  const mock = await settings(page)
  const number = page.getByLabel('شماره کارت'), holder = page.getByLabel('نام و نام خانوادگی دارنده')
  const toggle = page.getByRole('checkbox'), review = button(page, 'بررسی تغییرات')
  const reason = page.getByLabel('دلیل تغییر')
  await expect(number).toHaveAttribute('placeholder', mock.stored.masked_number)
  await expect(number).toHaveAttribute('type', 'password')
  await expect(toggle).toBeDisabled()
  await expect(reason).toHaveCount(0)
  await expect(page.getByText(/بین کارت‌به‌کارت، شارژ دستی و درگاه/)).toBeVisible()
  await number.fill('4242424242424243')
  await expect(page.getByRole('alert')).toContainText('با هم')
  await holder.fill(name)
  await expect(page.getByRole('alert')).toContainText('۱۶ رقمی')
  await number.fill(pan)
  await reason.fill(pan)
  await expect(page.getByRole('alert')).toContainText('در دلیل تغییر ننویسید')
  await expect(review).toBeDisabled()
  await reason.fill(purpose)
  await page.getByLabel('حداقل به تومان').fill('۵۰٬۰۰۰')
  await page.getByLabel('حداکثر به تومان').fill('۴۰٬۰۰۰')
  await expect(review).toBeDisabled()
  await page.getByLabel('حداکثر به تومان').fill('۶۵۰٬۰۰۰')
  await toggle.check()
  await review.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('•••• 4242')
  await expect(dialog).not.toContainText(name)
  await expect(dialog).not.toContainText(pan)
  await button(page, 'ذخیره تغییرات').dblclick()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.writes).toEqual([{ number: '4242424242424242', holder: name, minimum: 50000, maximum: 650000, enabled: true,
    revision: 6, rules_revision: 8, reason: purpose }])
  await expect(number).toHaveValue('')
  await expect(holder).toHaveValue('')
  await expect(page.locator('details')).toContainText('د•••')
  await expect(page.locator('body')).not.toContainText(name)
  for (const width of [1280, 360]) {
    await page.setViewportSize({ width, height: 780 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  await toggle.uncheck()
  await reason.fill('توقف موقت')
  await review.click()
  await button(page, 'ذخیره تغییرات').click()
  await expect(review).toBeDisabled()
  await expect(reason).toHaveCount(0)
  expect(mock.writes[1]).toMatchObject({ number: '', holder: '', revision: 7, rules_revision: 9, enabled: false })
})

test('card destination clears failed writes, requires refresh after concurrent change', async ({ page }) => {
  const mock = await settings(page)
  mock.status = 409
  const number = page.getByLabel('شماره کارت')
  await number.fill(pan)
  await page.getByLabel('نام و نام خانوادگی دارنده').fill(name)
  await page.getByLabel('دلیل تغییر').fill(purpose)
  await button(page, 'بررسی تغییرات').click()
  await button(page, 'ذخیره تغییرات').click()
  await expect(number).toBeDisabled()
  await expect(number).toHaveValue('')
  await expect(page.getByRole('alert')).not.toContainText('private')
  mock.stored.masked_number = '•••• •••• •••• 0001'
  await button(page, 'دریافت آخرین نسخه').click()
  await expect(number).toHaveAttribute('placeholder', mock.stored.masked_number)
  await expect(number).toBeEnabled()
  expect(mock.writes).toHaveLength(1)
})
