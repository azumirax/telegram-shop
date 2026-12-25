import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import { join } from 'node:path'

test('بازبینی مستقیم با قاب مسدود و حفظ سفارش در تغییر اندازه', async ({page},info) => {
  const dir = info.outputPath('preview')
  execFileSync(process.execPath, ['../scripts/review.mjs', dir])
  const errors: string[] = []
  page.on('pageerror', e => errors.push(e.message))
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()) })
  await page.route('**/*', route => {
    if (!route.request().url().endsWith('/Preview.html')) {
      errors.push('unexpected resource: '+route.request().resourceType())
      return route.abort()
    }
    return route.fulfill({
      path: join(dir,'Preview.html'),
      contentType: 'text/html',
      headers: { 'Content-Security-Policy': "frame-src 'none'; connect-src 'none'; object-src 'none'" },
    })
  })
  await page.goto('/Preview.html')
  await expect(page.locator('iframe')).toHaveCount(0)
  await expect(page.locator('.catalog .art')).toHaveCount(5)
  await page.context().setOffline(true)
  const controls = page.locator('#preview-tools')
  const shop = page.locator('#app')
  const width = async (label: string, value: number) => {
    await controls.getByText(label).click()
    await expect.poll(() => shop.evaluate(el => el.clientWidth)).toBe(value)
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(page.viewportSize()!.width)
  }
  await width('موبایل',390)
  await expect(shop.locator('.hamburger')).toBeVisible()
  await page.locator('.choices a').first().click()
  await page.locator('#quantity').fill('۱۲۰')
  await page.locator('button.example').click()
  await width('دسکتاپ',1440)
  await expect(shop.locator('.hamburger')).toBeHidden()
  await expect(page.locator('#recipient')).toHaveValue('sample_user')
  await expect(page.locator('.sum')).toContainText('۳۷۰٬۸۰۰')
  await width('خودکار',page.viewportSize()!.width)
  await page.locator('.overview button').click()
  await expect(page.locator('#mobile')).toBeVisible()
  expect(errors).toEqual([])
})
