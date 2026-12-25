// Read-only verification. Only the issuer's public image can leave the site.
import assert from 'node:assert/strict'
import { existsSync, mkdirSync } from 'node:fs'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { checkSeal, sealImage } from './seal.mjs'

const { chromium, expect } = createRequire(new URL('../frontend/package.json', import.meta.url))('@playwright/test')
const site = 'https://starino.top'
const routes = ['', 'services', 'prices', 'stars', 'premium', 'about', 'contact', 'faq', 'guide', 'delivery', 'refunds', 'terms', 'privacy']
const allowed = new Set([...routes, 'login', 'api/catalog'].map(slug => site + '/' + slug))
const disabled = 'فعلاً سامانه احراز هویت شماره تلفن فعال نیست.'
const folder = '/tmp/starino-proof'
const links = ['https://t.me/Stariino', 'https://t.me/Starino_Ad']
const share = site + '/share.png'

async function checkFiles() {
  const read = async url => {
    const response = await fetch(url, { redirect: 'error', signal: AbortSignal.timeout(20000) })
    assert.equal(response.status, 200, url)
    return response
  }
  const image = await read(share)
  assert.match(image.headers.get('content-type') ?? '', /^image\/png/)
  const png = Buffer.from(await image.arrayBuffer())
  assert.equal(png.subarray(0, 8).toString('hex'), '89504e470d0a1a0a')
  assert.equal(png.readUInt32BE(16), 1200)
  assert.equal(png.readUInt32BE(20), 630)
  const catalog = await (await read(site + '/api/catalog')).json()
  assert.equal(catalog.login_enabled, false)
  assert.equal(catalog.ordering_enabled, false)
  for (const [product, count] of [['stars', 22], ['premium', 3]]) {
    const values = Object.values(catalog[product])
    assert.equal(values.length, count, product)
    assert.ok(values.every(value => Number.isSafeInteger(value) && value > 0))
  }
  console.log('تصویر اشتراک و قیمت‌های ۲۲ بسته و ۳ دوره تأیید شدند.')
}

async function verify(browser, width) {
  const mobile = width === 390
  const device = mobile ? 'mobile' : 'desktop'
  const context = await browser.newContext({
    viewport: {width, height: mobile ? 844 : 960},
    isMobile: mobile, hasTouch: mobile, locale: 'fa-IR', serviceWorkers: 'block',
  })
  let blockAll = false
  let step = 'home'
  const failures = []
  let sealFetch
  await context.routeWebSocket('**/*', socket => {
    failures.push('unexpected socket')
    return socket.close()
  })
  await context.route('**/*', async route => {
    const request = route.request()
    if (!blockAll && request.url() === sealImage && request.method() === 'GET' && request.resourceType() === 'image') {
      assert.equal(request.headers().referer, site + '/')
      sealFetch ??= route.fetch({maxRedirects: 0, timeout: 8000}).catch(() => null)
      const result = await sealFetch
      if (result?.ok() && result.headers()['content-type']?.startsWith('image/')) {
        return route.fulfill({response: result})
      }
      return route.abort()
    }
    const get = request.method() === 'GET' && allowed.has(request.url())
    const quote = request.method() === 'POST' && request.url() === site + '/api/prices' &&
      request.postData() === JSON.stringify({product: 'stars', amount: 125})
    if (blockAll || (!get && !quote)) {
      failures.push('unexpected request')
      return route.abort()
    }
    // Browser-level redirects can bypass a second route handler. Stop at the first response.
    try {
      const response = await route.fetch({maxRedirects: 0, timeout: 20000})
      if (response.status() !== 200) {
        failures.push(response.status())
        return route.abort()
      }
      return route.fulfill({response})
    } catch {
      failures.push('network')
      return route.abort()
    }
  })
  const page = await context.newPage()
  page.setDefaultTimeout(20000)
  page.on('pageerror', () => failures.push('script'))
  const click = locator => mobile ? locator.tap() : locator.click()
  const shot = async name => {
    await page.evaluate(async () => {
      await document.fonts.ready
      if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
      window.scrollTo({top: 0, behavior: 'instant'})
    })
    await page.screenshot({
      path: join(folder, device + '-' + name + '.png'),
      type: 'png', fullPage: true, animations: 'disabled', scale: 'css',
      style: 'a[href^="tel:"], [autocomplete="tel"] { visibility:hidden !important }',
    })
  }
  try {
    await page.addInitScript(() => {
      window.vitals = { lcp: 0, cls: 0 }
      let start = -Infinity, last = -Infinity, score = 0
      new PerformanceObserver(list => {
        for (const entry of list.getEntries()) window.vitals.lcp = Math.round(entry.startTime)
      }).observe({type: 'largest-contentful-paint', buffered: true})
      new PerformanceObserver(list => {
        for (const shift of list.getEntries()) {
          if (shift.hadRecentInput) continue
          const time = shift.startTime
          if (time - last >= 1000 || time - start >= 5000) {
            start = time
            score = 0
          }
          last = time
          score += shift.value
          window.vitals.cls = Math.max(window.vitals.cls, score)
        }
      }).observe({type: 'layout-shift', buffered: true})
    })
    const titles = new Set()
    for (const slug of routes) {
      step = slug || 'home'
      const url = site + '/' + slug
      const response = await page.goto(url)
      assert.equal(response.status(), 200)
      await expect(page.locator('main h1')).toBeVisible()
      await checkSeal(page, response)
      await expect(page.locator('link[rel=canonical]')).toHaveAttribute('href', url)
      await expect(page.locator('meta[property="og:image"]')).toHaveAttribute('content', share)
      const title = await page.title()
      assert.ok(title.endsWith(' | استارینو') && title.length > 12)
      titles.add(title)
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      if (!slug) {
        await expect(page.locator('.catalog .later')).toHaveCount(3)
        await page.evaluate(async () => {
          await document.fonts.ready
          await Promise.all([...document.images].filter(img => !img.closest('#trust-seal')).map(img => img.decode()))
        })
        await page.waitForFunction(() => window.vitals.lcp > 0)
        const metrics = await page.evaluate(() => ({...window.vitals}))
        console.log(JSON.stringify({
          width, LCP_ms: metrics.lcp, CLS: Number(metrics.cls.toFixed(4)),
          html_bytes: (await response.body()).length,
        }))
        await shot('home')
        const footer = page.locator('footer')
        await footer.screenshot({path: join(folder, device + '-footer.png'), animations: 'disabled'})
        console.log('عرض', width, 'عرض طبیعی تصویر اینماد', await footer.locator('#trust-seal img').evaluate(img => img.naturalWidth))
      }
      if (slug === 'contact') {
        for (const link of links) await expect(page.locator('main a[href="' + link + '"]')).toBeVisible()
      }
      if (slug === 'prices') {
        await expect(page.locator('.price-list section').first().locator('tbody tr')).toHaveCount(22)
        await expect(page.locator('.price-list section').last().locator('tbody tr')).toHaveCount(3)
      }
    }
    assert.equal(titles.size, routes.length)
    for (const product of ['stars', 'premium']) {
      step = product
      const stars = product === 'stars'
      await page.goto(site + '/')
      await click(page.locator('.choices a[href="/' + product + '"]'))
      await expect(page).toHaveURL(site + '/' + product)
      if (stars) {
        await page.locator('#quantity').fill('۱۲۵')
        await click(page.locator('.toggle button').last())
      } else await click(page.locator('.periods button').nth(1))
      await expect(page.locator('.overview button')).toBeEnabled()
      await expect(page.locator('.sum')).toContainText('تومان')
      await expect(page.locator('#recipient')).toHaveValue('')
      await shot(product)
      const recipient = '@test_' + product
      await page.locator('#recipient').fill(recipient)
      await click(page.locator('.overview button'))
      await expect(page).toHaveURL(site + '/login')
      step = product + '/login'
      const field = page.locator('#mobile')
      await field.waitFor()
      blockAll = true
      const storage = () => page.evaluate(() => JSON.stringify([sessionStorage, localStorage, document.cookie]))
      const before = await storage()
      // A masked placeholder can never be a real subscriber. Block even allowed reads during input.
      await field.fill('۰۹' + '•'.repeat(9))
      const submit = page.locator('form button[type=submit]')
      if (stars) await click(submit)
      else await field.press('Enter')
      const warning = page.locator('form [role=alert]')
      await expect(warning).toHaveText(disabled)
      await expect(warning).toBeVisible()
      assert.ok(await field.evaluate(el => el.value.length === 11))
      assert.ok(before === await storage())
      await expect(page.locator('#code, [role=timer]')).toHaveCount(0)
      await field.fill('')
      if (stars) {
        await click(submit)
        await expect(warning).toHaveText(disabled)
        await expect(field).toHaveValue('')
        await shot('login')
      }
      assert.deepEqual(failures, [])
      blockAll = false
      if (stars) {
        await page.reload()
        await click(page.locator('a.back'))
      } else await page.goBack()
      step = product + '/return'
      await expect(page).toHaveURL(site + '/' + product)
      await expect(page.locator('#recipient')).toHaveValue(recipient)
      await expect(page.locator('.toggle button').nth(stars ? 1 : 0)).toHaveAttribute('aria-pressed', 'true')
      if (stars) await expect(page.locator('#quantity')).toHaveValue('۱۲۵')
      else await expect(page.locator('.periods button').nth(1)).toHaveAttribute('aria-pressed', 'true')
      await expect(page.locator('.overview button')).toBeEnabled()
    }
    assert.deepEqual(failures, [])
    console.log('۱۳ صفحه، دو محصول و توقف ورود در عرض', width, 'تأیید شدند.')
  } catch (error) {
    // Never include remote HTML, form data or contact details in CI output.
    throw Error('بررسی عمومی ناموفق بود، ' + device + ' / ' + step + ' (' + error.name + ') ' + failures.join(','))
  } finally {
    await context.close()
  }
}

await checkFiles()
mkdirSync(folder, {recursive: true, mode: 0o700})
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH || (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : undefined),
})
try {
  for (const width of [390, 1440]) await verify(browser, width)
} finally { await browser.close() }
