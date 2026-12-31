import { expect, test, type Page } from '@playwright/test'
import { randomBytes, randomInt } from 'node:crypto'
import { owner } from './fixture'
import { report } from './salesFixture'

const base = 'https://panel.example/admin/'
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const challenge = () => randomBytes(32).toString('base64url')
async function fixture(page: Page) {
  const session = { ...owner(), services_trial: true }
  const mock = { session, state: 'empty', expired: false, status: 200, actions: [] as string[],
    seconds: 90, code: String(randomInt(10 ** 12)).padStart(12, '0') }
  let id = ''
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('WebAuthn.enable')
  await cdp.send('WebAuthn.addVirtualAuthenticator', { options: {
    protocol: 'ctap2', transport: 'internal', hasResidentKey: true, hasUserVerification: true,
    isUserVerified: true, automaticPresenceSimulation: true,
  } })
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url())
    if (url.origin !== 'https://panel.example') return route.abort()
    if (url.pathname === '/admin/') return route.fulfill({ path: 'dist/index.html' })
    if (/^\/admin\/assets\/[\w.-]+$/.test(url.pathname)) return route.fulfill({ path: 'dist/' + url.pathname.slice(7) })
    if (url.pathname === '/api/login') mock.expired = false
    if (mock.expired) return route.fulfill({ status: 401 })
    if (['/api/login', '/api/session'].includes(url.pathname)) return route.fulfill({ json: session })
    if (url.pathname === '/api/sales') return route.fulfill({ json: report() })
    if (url.pathname !== '/api/owner/device') return route.fulfill({ status: 404 })
    expect(req.method()).toBe('POST')
    expect(req.headers()['x-csrf-token'] === session.csrf).toBe(true)
    const { action, credential, assertion, password } = req.postDataJSON()
    mock.actions.push(action)
    if (mock.status !== 200) return route.fulfill({ status: mock.status })
    if (action === 'start') {
      expect(Boolean(password)).toBe(true)
      return route.fulfill({ json: { expires_in: mock.seconds, publicKey: {
        challenge: challenge(), rp: { id: url.hostname, name: 'test' },
        user: { id: challenge(), name: 'owner', displayName: 'owner' },
        authenticatorSelection: { residentKey: 'preferred' }, pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
      } } })
    }
    if (action === 'register' || action === 'test') {
      if (credential) {
        expect(Boolean(credential.response.attestationObject && credential.response.clientDataJSON)).toBe(true)
        id = credential.rawId
      }
      return route.fulfill({ json: { expires_in: 90, publicKey: { challenge: challenge(),
        rpId: url.hostname, allowCredentials: [{ id, type: 'public-key' }] } } })
    }
    if (action === 'prove' || action === 'check') {
      expect(Boolean(assertion.rawId === id && assertion.response.signature)).toBe(true)
      expect(Buffer.from(assertion.response.authenticatorData, 'base64url')[32] & 4).toBe(4)
      if (action === 'check') return route.fulfill({ json: { state: 'verified' } })
      mock.state = 'pending'
      return route.fulfill({ json: { code: mock.code, expires_in: 300 } })
    }
    if (action === 'cancel') mock.state = 'empty'
    return route.fulfill({ json: { state: mock.state, expires_in: 250 } })
  })
  return mock
}

async function start(page: Page) {
  await page.getByLabel('رمز حساب مالک').fill(challenge())
  await button(page, 'ورود دوباره با حساب مالک').click()
}

for (const legacy of [false, true]) {
  test('private enrollment, independent activation and read-only test ' + (legacy ? 'without JSON helpers' : 'on mobile'), async ({ page }) => {
    const mock = await fixture(page)
    if (legacy) await page.addInitScript(() => {
      for (const method of ['parseRequestOptionsFromJSON', 'parseCreationOptionsFromJSON'])
        Object.defineProperty(PublicKeyCredential, method, { value: undefined })
      Object.defineProperty(PublicKeyCredential.prototype, 'toJSON', { value: undefined })
    })
    await page.setViewportSize({ width: 360, height: 750 })
    await page.goto(base + '#sales')
    await button(page, 'امنیت حساب').click()
    await expect(page).toHaveURL(/#passkey$/)
    await start(page)
    await button(page, 'ساخت کلید روی این دستگاه').click()
    await button(page, 'امتحان کلید جدید').click()
    await expect(page.getByRole('heading', { name: 'ثبت رو در کنسول تموم کنین' })).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(await page.evaluate(code => document.body.innerText.includes(code)
      && ![location.href, JSON.stringify(localStorage), JSON.stringify(sessionStorage)].some(s => s.includes(code)), mock.code)).toBe(true)
    expect(mock.actions).toEqual(['status', 'start', 'register', 'prove'])
    if (legacy) await page.reload()
    else {
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))
      })
    }
    await expect(page.getByText(/کد دوباره نمایش داده نمی‌شه/)).toBeVisible()
    expect(await page.evaluate(code => document.body.innerText.includes(code), mock.code)).toBe(false)
    mock.expired = true
    mock.state = 'active'
    await button(page, 'بررسی وضعیت ثبت').click()
    await page.locator('#username').fill('owner')
    await page.locator('#password').fill(challenge())
    await button(page, 'ورود به پنل').click()
    await button(page, 'آزمون کلید ثبت‌شده').click()
    await button(page, 'تایید با کلید عبور').click()
    await expect(page.getByText('تایید با کلید موفق بود')).toBeVisible()
    expect(mock.actions.slice(-3)).toEqual(['status', 'test', 'check'])
    await button(page, 'بازگشت به مدیریت فروش').click()
    await expect(page).toHaveURL(/#sales$/)
  })
}

test('reject, repeat, cancel and expire without creating a credential', async ({ page }) => {
  const mock = await fixture(page)
  await page.goto(base + '#passkey')
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  mock.status = 403
  await start(page)
  await expect(page.getByRole('alert')).toContainText('تایید نشد')
  await expect(page.getByLabel('رمز حساب مالک')).toHaveValue('')
  mock.status = 200
  await page.getByLabel('رمز حساب مالک').fill(challenge())
  await button(page, 'ورود دوباره با حساب مالک').evaluate((el: HTMLButtonElement) => { el.click(); el.click() })
  await button(page, 'لغو ثبت').click()
  await expect(page.getByLabel('رمز حساب مالک')).toBeVisible()
  expect(mock.actions).toEqual(['status', 'start', 'start', 'cancel'])
  mock.seconds = 1
  await start(page)
  await expect(page.getByRole('alert')).toContainText('مهلت')
  await expect(button(page, 'ساخت کلید روی این دستگاه')).toHaveCount(0)
  for (const [status, text] of [[409, 'عوض شده'], [429, 'تعداد تلاش'], [503, 'در دسترس نیست']] as const) {
    mock.status = status
    await button(page, 'بررسی وضعیت ثبت').click()
    await expect(page.getByRole('alert')).toContainText(text)
  }
})

test('device route is absent for a manager and for an owner outside the trial', async ({ page }) => {
  const mock = await fixture(page)
  mock.session.role = 'manager'
  await page.goto(base + '#passkey')
  await expect(page.getByRole('navigation')).toBeVisible()
  await expect(button(page, 'امنیت حساب')).toHaveCount(0)
  mock.session.role = 'owner'
  mock.session.services_trial = false
  await page.reload()
  await expect(page.getByRole('navigation')).toBeVisible()
  expect(mock.actions).toEqual([])
})
