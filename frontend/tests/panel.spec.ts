import { expect, test, type Page } from '@playwright/test'
import { owner } from './fixture'

const mobile = { width: 390, height: 780 }
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })

async function panel(page: Page, signedIn = true) {
  const state = owner()
  const mock = {
    state, signedIn, status: 0, history: new URLSearchParams(),
    writes: [] as Array<Record<string, unknown>>, logins: 0, historyRequests: 0,
  }
  await page.route('**/api/**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const action = url.pathname.split('/').at(-1)
    const fail = (status: number) => route.fulfill({
      status, json: { detail: 'private-data' }, headers: { 'Retry-After': '2' },
    })
    if (action === 'login') {
      mock.logins++
      if (mock.status) return fail(mock.status)
      if (request.postDataJSON().password !== 'sample') return fail(401)
      mock.signedIn = true
      return route.fulfill({ json: state })
    }
    if (!mock.signedIn) return fail(401)
    if (action === 'session') return route.fulfill({ json: state })
    if (action === 'history') {
      mock.history = url.searchParams
      mock.historyRequests++
      if (mock.status) return fail(mock.status)
      const offset = Number(mock.history.get('page')) === 2 ? 4 : 0
      const items = Array.from({ length: offset ? 1 : 4 }, (_, i) => ({
        actor: 'نیما', role: 'owner', revision: 10 - offset - i, at: '2026-12-24T06:58:00Z',
        source: 'web', kind: 'settings', before: 'هما', after: 'هما پلاس',
        reason: 'دلیل ' + (10 - offset - i) + ' <script>bad()</script>',
      }))
      return route.fulfill({ json: { total: 5, items } })
    }
    expect(request.method()).toBe('POST')
    expect(request.headers()['x-csrf-token']).toBe(state.csrf)
    if (action === 'logout') {
      mock.signedIn = false
      return route.fulfill({ status: 204 })
    }
    const payload = request.postDataJSON()
    mock.writes.push(payload)
    if (mock.status) return fail(mock.status)
    if (action === 'grants') state.manager!.grants = payload.grants
    else if (action === 'settings') state.shop_name = payload.shop_name
    else return fail(404)
    state.revision++
    return route.fulfill({ json: state })
  })
  return mock
}

async function fits(page: Page, name: string) {
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  if (process.env.PANEL_SCREENSHOTS) {
    await page.screenshot({ path: test.info().outputPath(name + '.png'), fullPage: true })
  }
}

test('login errors, rate limit, cleared password and logout', async ({ page }) => {
  const mock = await panel(page, false)
  await page.goto('./')
  await expect(page.getByLabel('نام کاربری')).toBeVisible()
  await fits(page, 'login')
  await page.setViewportSize(mobile)
  await page.getByLabel('نام کاربری').fill('sample')
  const password = page.locator('#password')
  await password.fill('wrong')
  await button(page, 'ورود به پنل').click()
  await expect(page.getByRole('alert')).toContainText('نام کاربری یا رمز عبور درست نیست')
  await expect(password).toHaveValue('')
  await fits(page, 'login-error')
  mock.status = 429
  await password.fill('sample')
  await button(page, 'ورود به پنل').click()
  await expect(page.getByRole('button', { name: /تا تلاش بعدی/ })).toBeDisabled()
  mock.status = 0
  await password.fill('sample')
  await button(page, 'ورود به پنل').click()
  await expect(page.getByRole('navigation')).toBeVisible()
  await button(page, 'خروج').click()
  await expect(password).toHaveValue('')
  expect(mock.logins).toBe(3)
  expect(mock.signedIn).toBe(false)
})

test('owner checks proposed grants before saving only once', async ({ page }) => {
  const mock = await panel(page)
  await page.goto('./')
  await button(page, 'دسترسی‌ها').click()
  await page.getByRole('switch', { name: 'ویرایش تنظیمات' }).click()
  await expect(page.getByRole('switch', { name: 'مشاهده تنظیمات' })).toBeChecked()
  await page.getByRole('switch', { name: 'ویرایش تنظیمات' }).click()
  await page.getByLabel('دلیل تغییر').fill('هماهنگی متن‌های ربات با نام فروشگاه')
  await fits(page, 'access')
  await button(page, 'بررسی تغییرات').click()
  await expect(page.getByRole('dialog')).toContainText('مشاهده تنظیمات')
  await fits(page, 'dialog')
  await page.keyboard.press('Escape')
  expect(mock.writes).toHaveLength(0)
  await page.setViewportSize(mobile)
  await fits(page, 'mobile-access')
  await button(page, 'بررسی تغییرات').click()
  await button(page, 'تأیید تغییر دسترسی').dblclick()
  await expect(page.getByRole('status')).toContainText('به‌روز شد')
  expect(mock.writes).toEqual([{
    grants: ['appearance.manage', 'settings.view'], revision: 7, reason: 'هماهنگی متن‌های ربات با نام فروشگاه',
  }])
})

test('appearance and restricted manager on mobile, permission revocation and expiry', async ({ page }) => {
  const { state } = await panel(page)
  Object.assign(state, { role: 'manager', name: 'مینا', manager: null, permissions: ['settings.view', 'appearance.manage'] })
  await page.goto('./')
  await expect(page.getByRole('link', { name: 'ویرایش در تلگرام' })).toHaveAttribute('href', state.bot_url)
  await expect(page.locator('.keyboard .key')).toHaveCount(7)
  await expect(page.locator('.keyboard .key').last()).toContainText('راهنمای فروشگاه')
  await fits(page, 'appearance')
  await page.setViewportSize(mobile)
  await fits(page, 'mobile-appearance')
  const cta = await page.getByRole('link').boundingBox()
  const nav = await page.getByRole('navigation').boundingBox()
  expect(cta!.y + cta!.height).toBeLessThan(nav!.y)
  await expect(button(page, 'دسترسی‌ها')).toHaveCount(0)
  await expect(button(page, 'تاریخچه')).toHaveCount(0)
  await button(page, 'تنظیمات').click()
  await expect(page.getByText('فقط مشاهده')).toBeVisible()
  await expect(button(page, 'ویرایش نام')).toHaveCount(0)
  state.permissions = ['appearance.manage']
  await button(page, 'تنظیمات').click()
  await expect(page.getByText('دسترسی شما تغییر کرده است')).toBeVisible()
  await button(page, 'بازگشت به ظاهر و منوها').click()
  await expect(page.locator('.keyboard')).toBeVisible()
  await page.route('**/api/session', route => route.fulfill({ status: 401 }))
  await button(page, 'ظاهر').click()
  await expect(page.getByText('برای ادامه دوباره وارد شوید.')).toBeVisible()
})

test('settings validation, save, reversible reset and stale revision handling', async ({ page }) => {
  const mock = await panel(page)
  await page.goto('./')
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, 'ویرایش نام').click()
  const input = page.getByLabel('نام جدید')
  await input.fill('ه')
  await expect(page.getByLabel('دلیل تغییر')).toHaveCount(0)
  await expect(button(page, 'بررسی تغییرات')).toBeDisabled()
  await page.setViewportSize(mobile)
  await fits(page, 'mobile-invalid')
  await input.fill('هما پلاس')
  await button(page, 'بررسی تغییرات').click()
  await expect(page.getByRole('dialog')).not.toContainText('دلیل تغییر')
  await expect(page.getByRole('dialog')).toContainText('هما پلاس')
  await button(page, 'ذخیره تغییرات').dblclick()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.writes).toEqual([{ revision: 7, reason: '', shop_name: 'هما پلاس' }])
  await button(page, 'بازنشانی به هما').click()
  await expect(input).toHaveValue('هما')
  await button(page, 'بررسی تغییرات').click()
  mock.status = 409
  mock.state.revision++
  mock.state.shop_name = 'جدید'
  await button(page, 'ذخیره تغییرات').click()
  await expect(page.getByRole('alert')).toContainText('نسخه جدید')
  await expect(page.getByText('جدید', { exact: true })).toBeVisible()
  expect(mock.writes).toHaveLength(2)
})

test('audit details are escaped, filtered requests restart at page one, and errors are recoverable', async ({ page }) => {
  const mock = await panel(page)
  await page.goto('./')
  await button(page, 'تاریخچه فعالیت‌ها').click()
  await page.locator('article button').first().click()
  await expect(page.locator('article dl')).toContainText('دلیل 10 <script>bad()</script>')
  await fits(page, 'history')
  await page.setViewportSize(mobile)
  await fits(page, 'mobile-history')
  expect((await button(page, 'فیلتر').boundingBox())!.height).toBeLessThan(50)
  await button(page, 'صفحه بعد').click()
  await expect(page.locator('article')).toHaveCount(1)
  await button(page, 'فیلتر').click()
  await page.getByLabel('بخش', { exact: true }).selectOption('settings')
  await expect(page.locator('article')).toHaveCount(4)
  await page.getByRole('searchbox').fill('هما')
  await expect.poll(() => mock.history.get('q')).toBe('هما')
  expect(mock.history.get('page')).toBe('1')
  expect(mock.history.get('kind')).toBe('settings')
  mock.status = 503
  await page.getByLabel('محل ثبت').selectOption('web')
  await expect(page.getByRole('alert')).toContainText('در دسترس نیست')
  mock.status = 0
  await button(page, 'تلاش دوباره').click()
  await expect(page.locator('article')).toHaveCount(4)
})

test('unavailable panel can retry and an unassigned manager sees no destinations', async ({ page }) => {
  const { state } = await panel(page)
  Object.assign(state, { role: 'manager', permissions: [], manager: null, appearance: null })
  await page.route('**/api/session', route => route.fulfill({ status: 503 }), { times: 1 })
  await page.goto('./')
  await expect(page.getByRole('alert')).toContainText('در دسترس نیست')
  await button(page, 'تلاش دوباره').click()
  await expect(page.getByText('بخشی برای شما فعال نیست')).toBeVisible()
  await expect(page.getByRole('navigation')).toHaveCount(0)
  state.permissions = ['settings.view']
  await button(page, 'بررسی دوباره دسترسی').click()
  await expect(page.getByText('فقط مشاهده')).toBeVisible()
})

test('shows the blue account buttons and lets owners filter deployment history', async ({ page }) => {
  const mock = await panel(page)
  await page.goto('./')
  await expect(page.locator('.keyboard > div').nth(1).locator('.key-primary')).toHaveCount(2)
  await button(page, 'تاریخچه فعالیت‌ها').click()
  await page.getByLabel('محل ثبت').selectOption('system')
  await expect.poll(() => mock.history.get('source')).toBe('system')
  await page.getByLabel('عضو', { exact: true }).selectOption('system')
  await expect.poll(() => mock.history.get('role')).toBe('system')
})
