// The fixture listens only on loopback. Its temporary credentials travel over stdin.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { once } from 'node:events'
import { existsSync, readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createInterface } from 'node:readline'
import { checkSeal, sealImage } from './seal.mjs'

const { chromium, expect } = createRequire(new URL('../frontend/package.json', import.meta.url))('@playwright/test')
const routes = ['', 'services', 'prices', 'stars', 'premium', 'about', 'contact', 'faq', 'guide', 'delivery', 'refunds', 'terms', 'privacy']
const closed = 'فعلاً سامانه احراز هویت شماره تلفن فعال نیست.'
const canonical = 'https://starino.top/'
const token = randomBytes(32).toString('hex')
const child = spawn('.venv/bin/python', ['-m', 'tests.serve_live'], {
  cwd: '../backend', stdio: ['pipe', 'pipe', 'inherit'],
})
const done = once(child, 'exit')
const lines = createInterface({ input: child.stdout })
let browser
try {
  child.stdin.write(token + '\n')
  const [line] = await Promise.race([
    once(lines, 'line', { signal: AbortSignal.timeout(30000) }),
    done.then(() => { throw Error('سرور آزمون اجرا نشد.') }),
  ])
  const [site, panel] = JSON.parse(line)
  for (const origin of [site, panel]) assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
  assert.notEqual(site, panel)
  await boundaries(site, panel)
  browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH || (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : undefined),
  })
  for (const width of [390, 1440]) await shop(site, width)
  await management(site, panel)
} finally {
  child.stdin.end()
  await browser?.close()
  const [code] = await done
  assert.equal(code, 0, 'پایگاه موقت حاوی اثر ناخواسته بود یا سرور متوقف نشد.')
}

async function boundaries(site, panel) {
  const get = path => fetch(site + path, { redirect: 'error' })
  const health = await (await get('/health')).json()
  assert.equal(health.login_enabled, false)
  assert.equal(health.ordering_enabled, false)
  const catalog = await (await get('/api/catalog')).json()
  assert.equal(catalog.login_enabled, false)
  assert.equal(catalog.ordering_enabled, false)
  assert.equal(Object.keys(catalog.stars).length, 22)
  assert.equal(Object.keys(catalog.premium).length, 3)
  const robots = await (await get('/robots.txt')).text()
  assert.match(robots, /Allow: \/\n/)
  assert.match(robots, /Disallow: \/api\//)
  assert.ok(robots.includes('Sitemap: ' + canonical + 'sitemap.xml'))
  const map = await (await get('/sitemap.xml')).text()
  const urls = Array.from(map.matchAll(/<loc>([^<]+)<\/loc>/g), hit => hit[1])
  assert.deepEqual(urls.sort(), routes.map(slug => canonical + slug).sort())
  for (const endpoint of ['start', 'resend', 'verify', 'confirm', 'quotes', 'orders', 'orders/test/receipt']) {
    const response = await fetch(site + '/api/' + endpoint, {
      method: 'POST', redirect: 'error', body: '{}',
      headers: { Origin: site, 'X-Starino': '1', 'Content-Type': 'application/json' },
    })
    assert.equal(response.status, 403, endpoint)
    assert.equal(response.headers.get('set-cookie'), null)
    assert.equal((await response.json()).message, closed)
  }
  for (const path of ['/api/orders', '/api/manage/me', '/api/manage/pricing']) {
    assert.equal((await get(path)).status, 403, path)
  }
  for (const path of ['/otp', '/payment', '/admin', '/console.html', '/orders']) {
    assert.equal((await get(path)).status, 404, path)
  }
  assert.equal((await fetch(panel + '/api/manage/me', {redirect: 'error'})).status, 403)
  const source = readFileSync('dist-live/index.html', 'utf8') + readFileSync('dist-live/pages.json', 'utf8')
  assert.ok(!/پیش‌نمایش|آزمایشی|ساختگی|نمونه|starino\.demo|sample_user|starino-private|2469940|5971940/.test(source))
  console.log('سلامت، نقشه سایت، جداسازی خروجی و بسته بودن APIها تأیید شد.')
}

async function openPage(origin, width, privatePanel = false) {
  const mobile = width < 500
  const page = await browser.newPage({
    viewport: { width, height: mobile ? 844 : 960 }, hasTouch: mobile, isMobile: mobile, locale: 'fa-IR',
  })
  page.setDefaultTimeout(15000)
  const failures = []
  let requests = 0
  page.on('pageerror', error => failures.push(error.name))
  page.on('response', response => { if (response.status() >= 400) failures.push(response.status()) })
  page.on('console', msg => {
    if (msg.text().includes(token) || /Content Security Policy/i.test(msg.text())) failures.push('console')
  })
  await page.route('**/*', route => {
    const req = route.request()
    const url = new URL(req.url())
    if (!privatePanel && req.method() === 'GET' && req.resourceType() === 'image' && req.url() === sealImage) {
      // Exercise the unavailable-image state without contacting the issuer in local tests.
      assert.equal(req.headers().referer, origin + '/')
      return route.fulfill({ status: 204 })
    }
    requests++
    const safePublic = req.method() === 'GET'
      ? req.resourceType() === 'document' || url.pathname === '/api/catalog'
      : req.method() === 'POST' && url.pathname === '/api/prices' &&
        req.headers()['x-starino'] === '1' && Object.keys(req.postDataJSON()).sort().join() === 'amount,product'
    if (url.origin !== origin || url.search || (!privatePanel && !safePublic)) {
      failures.push('unexpected request')
      return route.abort()
    }
    return route.continue()
  })
  return { page, requests: () => requests, failures }
}

async function inspectPages(page, site) {
  const titles = new Set()
  for (const slug of routes) {
    const response = await page.goto(site + '/' + slug)
    assert.equal(response.status(), 200)
    const url = canonical + slug
    await expect(page.locator('main h1')).toBeVisible()
    await checkSeal(page, response)
    await expect(page.locator('link[rel=canonical]')).toHaveAttribute('href', url)
    await expect(page.locator('meta[property="og:url"]')).toHaveAttribute('content', url)
    await expect(page.locator('meta[property="og:image"]')).toHaveAttribute('content', canonical + 'share.png')
    assert.equal(JSON.parse(await page.locator('script[type="application/ld+json"]').textContent()).url, url)
    assert.ok(await page.locator('meta[name=description]').getAttribute('content'))
    assert.ok(!(await response.text()).includes('noindex'))
    assert.ok((await page.locator('noscript').textContent()).includes('<h1>'))
    titles.add(await page.title())
    assert.ok(!/پیش‌نمایش|آزمایشی|نمونه/.test(await page.locator('body').innerText()), slug)
    if (slug === 'contact') {
      for (const link of ['https://t.me/Stariino', 'https://t.me/Starino_Ad', 'tel:09' + '0'.repeat(9)]) {
        await expect(page.locator('main a[href="' + link + '"]')).toBeVisible()
      }
    }
    if (slug === 'prices') await expect(page.locator('tbody tr')).toHaveCount(25)
  }
  assert.equal(titles.size, routes.length)
}

async function shop(site, width) {
  const { page, requests, failures } = await openPage(site, width)
  const click = locator => width === 390 ? locator.tap() : locator.click()
  try {
    if (width === 1440) await inspectPages(page, site)
    for (const product of ['stars', 'premium']) {
      await page.goto(site)
      await expect(page.locator('.catalog .later')).toHaveCount(3)
      await click(page.locator('.choices a[href="/' + product + '"]'))
      await expect(page).toHaveURL(site + '/' + product)
      const stars = product === 'stars'
      if (stars) {
        await page.locator('#quantity').fill('۱۲۵')
        await expect(page.locator('.sum')).toContainText('۳۸۶٬۲۵۰')
        await click(page.locator('.toggle button').last())
      } else {
        await click(page.locator('.periods button').nth(1))
        await expect(page.locator('.sum')).toContainText('۳٬۲۹۳٬۹۴۰')
      }
      const recipient = '@user_' + product
      await page.locator('#recipient').fill(recipient)
      await click(page.locator('.overview button'))
      await expect(page).toHaveURL(site + '/login')
      const input = page.locator('#mobile')
      await input.waitFor()
      await expect(page.locator('meta[name=robots]')).toHaveAttribute('content', /noindex/)
      const storage = () => page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.cookie]))
      const before = await storage()
      const n = requests()
      const mobile = '09' + '1'.repeat(9)
      await input.fill(mobile)
      if (stars) await click(page.locator('form button[type="submit"]'))
      else await input.press('Enter')
      await expect(page.getByRole('alert')).toHaveText(closed)
      await expect(input).toHaveValue(mobile)
      await expect(page).toHaveURL(site + '/login')
      await expect(page.locator('#code, [role=timer]')).toHaveCount(0)
      assert.equal(requests(), n)
      assert.ok((await storage()) === before)
      assert.equal((await page.context().cookies()).length, 0)
      if (stars) {
        await page.reload()
        await expect(input).toHaveValue('')
        await click(page.locator('a.back'))
      } else await page.goBack()
      await expect(page).toHaveURL(site + '/' + product)
      await expect(page.locator('#recipient')).toHaveValue(recipient)
      await expect(page.locator('.toggle button').nth(stars ? 1 : 0)).toHaveAttribute('aria-pressed', 'true')
      if (stars) await expect(page.locator('#quantity')).toHaveValue('۱۲۵')
      else await expect(page.locator('.periods button').nth(1)).toHaveAttribute('aria-pressed', 'true')
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    }
    assert.deepEqual(failures, [])
    console.log('انتخاب دو محصول و توقف ورود در عرض', width, 'تأیید شد.')
  } finally { await page.close() }
}

async function management(site, panel) {
  const {page, failures} = await openPage(panel, 1440, true)
  const click = name => page.getByRole('button', {name,exact:true}).click()
  try {
    const response = await page.goto(panel)
    assert.match(response.headers()['x-robots-tag'], /noindex/)
    await page.locator('#token').fill(token)
    await click('ورود به پنل')
    await expect(page.locator('#page-title')).toHaveText('صف سفارش‌ها')
    // The title is set before the queue request resolves. Navigation unlocks after that read.
    await expect(page.locator('#workspace')).not.toHaveAttribute('aria-busy', 'true')
    await page.locator('#nav-controls').click()
    for (const service of ['login', 'ordering']) {
      await expect(page.locator('#service-' + service + ' button')).toBeDisabled()
    }
    await page.locator('#nav-pricing').click()
    await page.locator('input[name=rate]').fill('۲۱۰۰۰۰')
    await click('ثبت نرخ دستی')
    await click('تأیید نهایی')
    await expect(page.locator('#notice')).toHaveText('تنظیمات قیمت ثبت شد.')
    const catalog = await (await fetch(site + '/api/catalog', { redirect: 'error' })).json()
    assert.equal(catalog.stars['100'], 324450)
    await page.locator('#nav-content').click()
    await expect(page.locator('#workspace')).not.toHaveAttribute('aria-busy', 'true')
    await page.locator('#display > summary').click()
    await page.locator('#display [name=hero]').fill('متن بازبینی مستقل')
    await page.locator('#display [name=first]').selectOption('premium')
    await page.locator('#display [name=reason]').fill('تغییر خصوصی')
    await click('ذخیرهٔ مشخصات سایت')
    await click('تأیید نهایی')
    await expect(page.locator('#notice')).toHaveText('مشخصات سایت ذخیره شد.')
    const visitor = await openPage(site,390)
    try {
      await visitor.page.goto(site)
      await expect(visitor.page.locator('.hero .copy p')).toHaveText('متن بازبینی مستقل')
      await expect(visitor.page.locator('.catalog a').first()).toHaveAttribute('href','/premium')
      assert.deepEqual(visitor.failures, [])
    } finally { await visitor.page.close() }
    await click('خروج')
    await expect(page.locator('#workspace')).toBeHidden()
    assert.equal(await page.evaluate(() => localStorage.length + sessionStorage.length), 0)
    assert.deepEqual(failures, [])
    console.log('مدیریت محلی، قفل خدمات و تغییر نرخ تا کاتالوگ عمومی تأیید شد.')
  } finally { await page.close() }
}
