import { expect, test, type Page } from '@playwright/test'
import { owner } from './fixture'
import type { IdentityCase } from '../src/identity'

const button = (p: Page, name: string) => p.getByRole('button', { name, exact: true })
const mobile = { width: 390, height: 780 }
const date = '2026-12-25T10:00:00Z'

async function panel(page: Page, manager = false) {
  const session = owner()
  if (manager) {
    session.role = 'manager'
    session.permissions = ['identity.review']
    session.manager = null
    session.appearance = null
  }
  const item: IdentityCase = { id: 8, revision: 3, user_id: 123, state: 'pending', submitted_at: date,
    expires_at: '2026-12-31T10:00:00Z', phone_suffix: '0000', suffix: '1234', checks: ['تصویر خوانا است.', 'رضایت تایید شد.'],
    correction: null, reason: '', events: [] }
  const rules = { channels: [], support: null, phone_limit: 650000, full_limit: 10000000, day_start_minutes: 0,
    methods: [], notify_owner: false, maximum: null, minimum: null, invoice_minutes: null,
    sms: { template_id: 333, ttl_seconds: 120, resend_seconds: 60, max_attempts: 5, hourly_limit: 5, parameter: 'CODE' },
    kyc: { draft_hours: 24, approved_hours: 24, pending_days: 7, rejected_days: 7, correction_days: 7, checks: item.checks } }
  const mock = { session, item, rules, calls: [] as string[], queries: [] as string[], media: [] as string[],
    decisions: [] as object[], status: 0, writes: [] as object[], image: Buffer.alloc(0), video: Buffer.alloc(0) }
  await page.route('**/api/**', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const name = url.pathname.substring(5)
    mock.calls.push(name)
    if (name === 'session') return route.fulfill({ json: session })
    if (req.method() === 'POST') expect(req.headers()['x-csrf-token']).toBe(session.csrf)
    if (name === 'identity') {
      mock.queries.push(url.searchParams.get('q') ?? '')
      return route.fulfill({ json: { items: [item], total: 1, phone_limit: rules.phone_limit, full_limit: rules.full_limit,
        policy_revision: 4, summary: { pending: 1, approved: 0, correction: 0 } } })
    }
    if (name === 'identity/decision') {
      const body = req.postDataJSON()
      mock.decisions.push(body)
      if (mock.status) return route.fulfill({ status: mock.status })
      item.state = body.decision
      item.reason = body.reason
      item.correction = body.correction
      item.events.push({ actor_id: 77, event: body.decision, at: date, kind: body.correction, reason: body.reason })
      return route.fulfill({ json: { state: item.state } })
    }
    if (name === 'identity/media') {
      const { kind } = req.postDataJSON()
      expect(req.postDataJSON()).toEqual({ id: 8, revision: 3, kind })
      mock.media.push(kind)
      if (mock.status) return route.fulfill({ status: mock.status })
      const video = kind === 'video'
      return route.fulfill({ body: video ? mock.video : mock.image, contentType: video ? 'video/mp4' : 'image/jpeg' })
    }
    if (name === 'customers') return route.fulfill({ json: { items: [], total: 0 } })
    if (name === 'rules') {
      if (req.method() === 'POST') {
        mock.writes.push(req.postDataJSON())
        mock.rules = req.postDataJSON().rules
      }
      return route.fulfill({ json: { revision: 4 + mock.writes.length, rules: mock.rules } })
    }
    return route.fulfill({ status: 404 })
  })
  await page.goto('./')
  return mock
}

test('authorized manager sees only queue, asks for a correction and sees its history without file access', async ({ page }) => {
  await page.setViewportSize(mobile)
  const mock = await panel(page, true)
  await expect(page.getByRole('navigation').getByRole('button')).toHaveCount(1)
  await page.getByRole('searchbox').fill('K-۸')
  await expect.poll(() => mock.queries.at(-1)).toBe('K-8')
  await button(page, 'بررسی').click()
  await page.getByLabel('تصمیم').selectOption('correction')
  await page.getByLabel('بخش نیازمند اصلاح').selectOption('pan')
  await page.getByLabel('دلیل بررسی').fill('اطلاعات کارت تطبیق ندارد.')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await button(page, 'مرور و ثبت نتیجه').click()
  await expect(page.getByRole('dialog')).toContainText('۶۵۰٬۰۰۰')
  await button(page, 'ثبت و اعلام نتیجه').dblclick()
  await button(page, 'سابقه').click()
  await expect(page.getByRole('dialog')).toContainText('شماره کارت')
  await expect(page.getByRole('dialog')).toContainText('اطلاعات کارت تطبیق ندارد.')
  expect(mock.decisions).toEqual([{ id: 8, revision: 3, policy_revision: 4, decision: 'correction',
    correction: 'pan', checks: [false, false], confirmed: true, reason: 'اطلاعات کارت تطبیق ندارد.' }])
  expect(mock.media).toHaveLength(0)
  expect([...new Set(mock.calls)]).toEqual(['session', 'identity', 'identity/decision'])
})

test('revoked permission closes the active review and a stale decision is never resubmitted', async ({ page }) => {
  const mock = await panel(page, true)
  await button(page, 'بررسی').click()
  await page.getByLabel('تصمیم').selectOption('rejected')
  await page.getByLabel('دلیل بررسی').fill('مدارک مطابقت ندارند.')
  await button(page, 'مرور و ثبت نتیجه').click()
  mock.status = 409
  await button(page, 'ثبت و اعلام نتیجه').click()
  await expect(page.getByRole('alert')).toContainText('نتیجه شما ثبت نشد')
  await expect(button(page, 'مرور و ثبت نتیجه')).toBeDisabled()
  await button(page, 'بازگشت به صف').click()
  await button(page, 'بررسی').click()
  mock.session.permissions = []
  mock.status = 403
  await button(page, 'مشاهده کارت بانکی').click()
  await expect(page.getByText('دسترسی شما تغییر کرده است')).toBeVisible()
  expect(mock.decisions).toHaveLength(1)
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('owner configures criteria and retention, reviews differences and can navigate directly to Telegram', async ({ page }) => {
  const mock = await panel(page)
  await button(page, 'تنظیمات فروشگاه').click()
  await button(page, 'احراز کامل').click()
  await expect(page.getByRole('link', { name: 'ویرایش پیام‌ها در ربات' })).toHaveAttribute('href', mock.session.bot_url)
  await page.getByLabel('فرصت اصلاح').fill('31')
  await expect(page.getByRole('alert')).toContainText('۱۶۸')
  await page.getByLabel('فرصت اصلاح').fill('14')
  await button(page, 'افزودن معیار').click()
  await page.getByLabel('معیار ۳', { exact: true }).fill(mock.item.checks[0])
  await expect(page.getByRole('alert')).toContainText('متفاوت')
  await page.getByLabel('معیار ۳', { exact: true }).fill('تاریخ بررسی شد.')
  await button(page, 'حذف معیار ۲').click()
  await page.getByLabel('دلیل تغییر').fill('آزمون تغییر سیاست')
  await page.setViewportSize(mobile)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await button(page, 'مرور و ذخیره').click()
  await expect(page.getByRole('dialog')).toContainText('رضایت تایید شد.')
  await expect(page.getByRole('dialog')).toContainText('تاریخ بررسی شد.')
  await button(page, 'تایید و ذخیره').dblclick()
  await expect(page.getByRole('status')).toContainText('ذخیره شد')
  expect(mock.writes).toHaveLength(1)
  expect(mock.rules.kyc.checks).toEqual(['تصویر خوانا است.', 'تاریخ بررسی شد.'])
  expect(mock.rules.kyc.correction_days).toBe(14)
})

test('approval requires decoded photos, watched video, all checks and explicit confirmation', async ({ page }) => {
  const mock = await panel(page)
  await button(page, 'کاربران').click()
  await button(page, 'احراز کامل').click()
  await button(page, 'بررسی').click()
  await page.getByLabel('دلیل بررسی').fill('مدارک تطبیق دارند.')
  const submit = button(page, 'مرور و ثبت نتیجه')
  await expect(submit).toBeDisabled()
  await button(page, 'مشاهده کارت بانکی').click()
  await expect(page.getByRole('alert')).toContainText('نمایش مدرک ممکن نشد')
  // Only a blank canvas is recorded, never a camera or a real customer file.
  const media = await page.evaluate(async () => {
    const canvas = document.createElement('canvas')
    canvas.width = canvas.height = 32
    const ctx = canvas.getContext('2d')!
    const stream = canvas.captureStream(10)
    const recording = new MediaRecorder(stream, { mimeType: 'video/mp4;codecs=vp9' })
    const clip = new Promise<Blob>(resolve => { recording.ondataavailable = event => resolve(event.data) })
    recording.start()
    for (let i = 0; i < 5; i++) {
      ctx.fillStyle = i % 2 ? '#f00' : '#00f'
      ctx.fillRect(0, 0, 32, 32)
      await new Promise(resolve => setTimeout(resolve, 120))
    }
    recording.stop()
    stream.getTracks().forEach(track => track.stop())
    return { image: canvas.toDataURL('image/jpeg').split(',')[1], video: Array.from(new Uint8Array(await (await clip).arrayBuffer())) }
  })
  mock.image = Buffer.from(media.image, 'base64')
  mock.video = Buffer.from(media.video)
  for (const name of ['مشاهده کارت بانکی', 'مشاهده تعهدنامه و مدرک هویتی']) {
    await button(page, name).click()
    const photo = page.getByRole('dialog').locator('img')
    await expect.poll(() => photo.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(32)
    const src = await photo.getAttribute('src')
    await button(page, 'بستن').click()
    expect(await page.evaluate(async url => fetch(url!).then(() => true, () => false), src)).toBe(false)
  }
  await page.getByRole('checkbox').first().check()
  await button(page, 'مشاهده ویدیوی رضایت').click()
  await page.locator('video').evaluate((v: HTMLVideoElement) => v.play())
  await expect(page.getByText('ویدیو را از ابتدا تا انتها با صدا ببینید.')).toHaveCount(0)
  await button(page, 'بستن').click()
  await expect(submit).toBeDisabled()
  await page.getByRole('checkbox').last().check()
  await submit.click()
  await expect(page.getByRole('dialog')).toContainText('۱۰٬۰۰۰٬۰۰۰')
  await button(page, 'ثبت و اعلام نتیجه').dblclick()
  await expect(button(page, 'سابقه')).toBeVisible()
  expect(mock.decisions).toEqual([{ id: 8, revision: 3, policy_revision: 4, decision: 'approved', correction: null,
    checks: [true, true], confirmed: true, reason: 'مدارک تطبیق دارند.' }])
})
