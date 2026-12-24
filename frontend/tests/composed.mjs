// Only for the isolated CI fixture populated by tests/panel_probe.py.
import assert from 'node:assert/strict'
import { chromium, expect } from '@playwright/test'

const origin = 'http://127.0.0.1:8765'
const browser = await chromium.launch()
try {
  const page = await browser.newPage()
  const failures = []
  page.on('pageerror', () => failures.push('page error'))
  page.on('console', message => {
    if (/content security policy|content-security-policy/i.test(message.text())) failures.push('CSP violation')
  })
  page.on('response', response => {
    if (response.url().startsWith(origin + '/admin/') && !response.ok()) failures.push('asset failed')
  })
  const response = await page.goto(origin + '/admin/')
  assert(response?.headers()['content-security-policy']?.includes("default-src 'self'"))
  assert.equal(page.url(), origin + '/admin/')
  await page.getByLabel('نام کاربری').fill('owner')
  await page.locator('#password').fill('syntheticOwnerTest')
  await page.getByRole('button', { name: 'ورود به پنل', exact: true }).click()
  await expect(page.getByRole('navigation')).toBeVisible()
  await expect(page.locator('.profile')).toContainText('مالک')
  const title = await page.locator('.brand h2').innerText()
  const tag = /فروشگاه ([a-f0-9]{12})$/.exec(title)?.[1]
  assert(tag, 'Expected the stored name created in the isolated Compose test')
  await expect(page.locator('.keyboard')).toContainText('راهنما ' + tag)
  await expect(page.locator('.reply')).toContainText('فروشگاه ' + tag)
  await page.evaluate(() => document.fonts.ready)
  assert(await page.evaluate(() => [...document.fonts].some(font =>
    font.family.includes('Vazirmatn') && font.status === 'loaded')))
  await page.getByRole('button', { name: 'خروج', exact: true }).click()
  await expect(page.locator('#username')).toBeVisible()
  assert.equal((await page.request.get(origin + '/api/session')).status(), 401)
  assert.deepEqual(failures, [])
  console.log('Compose panel sign-in, synchronized preview, assets and sign-out passed')
} finally {
  await browser.close()
}
