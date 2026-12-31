import * as sales from '../src/sales'
import { id as salesId, report } from './salesFixture'
import { changes as serviceChanges, draft as serviceDraft, serviceLink, validate as validateService, type Snapshot as ServiceSnapshot } from '../src/services'
import { mayChange, trialAddress, type Wallets } from '../src/tonWallets'
import { inventory, keys, limits, parseSupply, riskDisplay, riskValue, supplyRows, validReference } from '../src/tonOperations'
import { coins, draft, exact, validate } from '../src/ton'
import { describe, expect, it } from 'vitest'
import { cardDigits, cardError } from '../src/card'
import { validCaseQuery, validDecisionReason } from '../src/identity'
import { gatewayStatus, kycIssue, amount, rial, validTransfer, validQuery, validUser, latin, operationError } from '../src/business'
import { activationHint, type ProviderState, gatewayEndpoints, resultLabel } from '../src/providers'
import { ApiError, errorMessage } from '../src/api'
import { availableSections, botLink, lengthOf, menuRows, sampleMessage, time,
  toggleGrant, validName, validReason } from '../src/model'
import { appearance, owner } from './fixture'

describe('authorization', () => {
  it('allows only owners to see access management', () => {
    const session = owner()
    expect(availableSections(session)).toContain('access')
    session.role = 'manager'
    expect(availableSections(session)).not.toContain('access')
    session.permissions = []
    expect(availableSections(session)).toEqual([])
  })
  it('edit requires view and removing view removes edit', () => {
    const selected = toggleGrant(['history.view'], 'settings.edit')
    expect(selected).toEqual(['settings.view', 'settings.edit', 'history.view'])
    expect(toggleGrant(selected, 'settings.view')).toEqual(['history.view'])
  })
  it('rejects unsafe Telegram destinations', () => {
    expect(botLink(owner().bot_url)).toBe(owner().bot_url)
    for (const url of ['javascript:foo', 'https://t.me@x.test/b?start=appearance', 'http://t.me/b?start=appearance']) {
      expect(botLink(url)).toBe('')
    }
  })
  it('never reveals server errors', () => {
    expect(errorMessage(new Error('secret'))).not.toContain('secret')
    expect(errorMessage(new ApiError(409))).toContain('نسخه جدید')
  })
})
describe('Persian display and validation', () => {
  it('sorts only visible customer buttons, rightmost first', () => {
    expect(menuRows(appearance).map(([, row]) => row.map(b => b.emoji)))
      .toEqual([['🛍️'], ['👤', '💳'], ['📦', '🎧'], ['👥', '🧭']])
  })
  it('substitutes variables once, including literal dollar signs', () => {
    expect(sampleMessage('{shop_name} {first_name} {shop_name}', '$&')).toBe('$& سارا $&')
  })
  it('uses trimmed Unicode code points and enforces both bounds', () => {
    expect(lengthOf(' 🧭 ')).toBe(1)
    expect(validName(' آ ')).toBe(false)
    expect(validName(' هما ')).toBe(true)
    expect(validName('ب'.repeat(40))).toBe(true)
    expect(validName('ب'.repeat(41))).toBe(false)
    expect(validReason('  ')).toBe(false)
    expect(validReason('a\u2066b')).toBe(false)
    expect(validName('\u200c\u200c')).toBe(false)
    expect(validName('هما 🧭')).toBe(true)
    expect(validReason('ب'.repeat(160))).toBe(true)
    expect(validReason('ب'.repeat(161))).toBe(false)
  })
  it('uses Tehran local time', () => {
    expect(time(new Date('2026-12-24T06:58:00Z'))).toBe('۱۰:۲۸')
  })
})

describe('financial inputs', () => {
  it('accepts only positive whole toman with valid thousands grouping', () => {
    expect(amount(' ۲۵۰٬۰۰۰ ')).toBe(250000)
    expect(amount('١٥٠,٠٠٠')).toBe(150000)
    expect(amount('')).toBeNull()
    for (const v of ['۰', '+1', '-1', '1e5', '12.3', '10,00', '۱,۰۰۰۰', '1000000000000001'])
      expect(amount(v)).toBeNaN()
  })
  it('normalizes bank references without numeric conversion or trimming leading zeros', () => {
    expect(latin(' ۰۰اب۱۲ ')).toBe('00اب12')
    expect(latin(' ۰١2۳ab ')).toBe('0123ab')
    expect(validTransfer('۰١2۳ab')).toBe(true)
    for (const v of ['۱۲', '۱۲abc!', '۰۰ ۱۲۴۵', 'a'.repeat(97)]) expect(validTransfer(v)).toBe(false)
  })
  it('restricts searches to precise Telegram IDs and deposit UUIDs', () => {
    expect(validUser('۱۲۳')).toBe(true)
    expect(validUser(String(2 ** 52))).toBe(false)
    expect(validQuery('10000000-1000-4000-8000-100000000000')).toBe(true)
    expect(validQuery('1&state=unknown')).toBe(false)
  })
  it('does not invite a second credit on timeout or a lost response', () => {
    for (const failure of [new TypeError(), new ApiError(503), new ApiError(408)])
      expect(operationError(failure)).toContain('نتیجه مشخص نیست')
    expect(operationError(new ApiError(422, 0, 'limit_exceeded', 250000))).toContain('۲۵۰٬۰۰۰')
  })
})

describe('identity verification', () => {
  it('grants reviewers only the case queue, withholding owner reports and settings', () => {
    const reviewer = owner()
    reviewer.role = 'manager'
    reviewer.permissions = ['identity.review']
    expect(availableSections(reviewer)).toEqual(['identity'])
    expect(toggleGrant(['identity.review'], 'identity.review')).toEqual([])
    reviewer.permissions = ['settings.view']
    expect(availableSections(reviewer)).not.toContain('identity')
  })
  it('accepts a user ID or case key, without collecting phone numbers or links as reasons', () => {
    expect(validCaseQuery('K-۱۲۳')).toBe(true)
    expect(validCaseQuery('۱۲۳')).toBe(true)
    expect(validCaseQuery('K--12')).toBe(false)
    expect(validDecisionReason('عکس واضح نیست')).toBe(true)
    expect(validDecisionReason('۱.۲.۳.۴.۵')).toBe(false)
    expect(validDecisionReason('۱۱۱۱ ۲۲۲۲ ۳۳۳۳ ۴۴۴۴')).toBe(false)
    expect(validDecisionReason('https://example.test/')).toBe(false)
  })
  it('accepts only distinct single-line checks and bounded retention periods', () => {
    const policy = { checks: ['الف', 'ب'], draft_hours: 1, approved_hours: 168, pending_days: 1, correction_days: 30, rejected_days: 7 }
    expect(kycIssue(policy)).toBe('')
    for (const checks of [[], ['الف', 'الف'], [' الف'], ['الف\nب'], ['الف '], ['آ'.repeat(161)], Array.from({length: 9}, (_, i) => String(i))])
      expect(kycIssue({ ...policy, checks })).not.toBe('')
    for (const change of [{draft_hours: 0}, {approved_hours: 169}, {pending_days: 0}, {rejected_days: 31}, {correction_days: 2.5}])
      expect(kycIssue({ ...policy, ...change })).not.toBe('')
  })
})

describe('service controls', () => {
  it('builds only fixed addresses on the panel origin without reading the API callback strings', () => {
    const origin = 'https://panel.example.invalid'
    expect(gatewayEndpoints(origin).map(item => item.url)).toEqual([
      origin + '/payments/bezanbecard/return', origin + '/payments/bezanbecard/webhook',
    ])
  })
  it('directs operators to the private menu and shows only missing credentials', () => {
    const gateway = { encryption_ready: true, gateway: {}, configured: false } as ProviderState
    expect(activationHint(gateway)).toContain('منوی خصوصی سرور')
    expect(activationHint({ ...gateway, configured: true, return_configured: true })).toContain('راز وب‌هوک')
    expect(activationHint({ ...gateway, configured: true, webhook_configured: true })).toContain('راز بازگشت')
  })
  it('distinguishes gateway outcomes, exact rial and settlement in the sandbox', () => {
    const row = { state: 'unknown' as const, gateway_status: 'succeeded', issue: false, sandbox: true }
    expect(gatewayStatus(row).label).toBe('نیاز به بررسی')
    expect(gatewayStatus({ ...row, state: 'settled' }).hint).toContain('آزمایشی')
    expect(gatewayStatus({ ...row, state: 'settled', issue: true }).label).toBe('نیاز به بررسی')
    expect(gatewayStatus({ ...row, gateway_status: 'private-data' }).label).toBe('در حال بررسی')
    for (const [gateway_status, label] of Object.entries({
      partially_paid: 'پرداخت ناقص', requires_review: 'نیاز به بررسی', overpaid: 'اضافه‌واریز', late: 'واریز دیرهنگام',
      duplicate_transfer: 'انتقال تکراری', mismatch: 'مغایرت', canceled: 'لغو شده', processing: 'در حال بررسی',
      requires_payment: 'در انتظار پرداخت', expired: 'منقضی شده',
    })) expect(gatewayStatus({ ...row, gateway_status }).label).toBe(label)
    expect(rial(2000013)).toBe('۲٬۰۰۰٬۰۱۳ ریال')
    expect(rial(0)).toBe('۰ ریال')
    expect(rial(null)).toBe('نامعلوم')
  })
  it('keeps unknown results private and distinguishes SMS acceptance from verification', () => {
    expect(resultLabel('private-data')).not.toContain('private-data')
    expect(resultLabel('sent')).toContain('پذیرفته شد')
    expect(resultLabel('sent')).not.toContain('تایید')
  })
  it('receipt and credit permission grants are independent', () => {
    const state = owner()
    state.role = 'manager'
    state.permissions = ['wallet.credit']
    expect(availableSections(state)).toEqual(['credit'])
    state.permissions = ['receipt.review']
    expect(availableSections(state)).toEqual(['finance'])
    expect(toggleGrant(['receipt.review', 'wallet.credit'], 'receipt.review')).toEqual(['wallet.credit'])
  })
})

describe('protected settings', () => {
  it('normalizes Persian and Arabic card digits but rejects partial changes, unsafe holders and private reasons', () => {
    const pan = cardDigits('۴۲۴۲-۴۲۴۲ ٤٢٤٢ ٤٢٤٢')
    const holder = 'دارنده نمونه'
    expect(cardError('', '', 'ویرایش بازه')).toBe('')
    expect(cardError(pan, holder, 'ویرایش مقصد')).toBe('')
    for (const [number, person] of [['', holder], [pan, ''], [pan, '۱۱'], [pan, '!!'], [pan, '<نام>'], ['0'.repeat(16), holder]]) {
      expect(cardError(number, person, 'ویرایش مقصد')).toBeTruthy()
    }
    for (const reason of [holder, 'کارت ۴۲۴۲-۴۲۴۲-۴۲۴۲', pan]) expect(cardError(pan, holder, reason)).toBeTruthy()
  })
})

describe('TON settings', () => {
  it('keeps exact nanoTON and basis points without rounding', () => {
    expect(coins('9223372036854775807')).toBe('9223372036.854775807 TON')
    expect(exact('۹۲۲۳۳۷۲۰۳۶٫۸۵۴۷۷۵۸۰۷', 9)).toBe('9223372036854775807')
    expect(exact('0.000000001', 9)).toBe('1')
    expect(exact('۵٫۰۷', 2)).toBe('507')
    for (const bad of ['1.0000000001', '9223372036.854775808', '1e3', '-1', '1,2', '', 'NaN', 'Infinity'])
      expect(exact(bad, 9)).toBeNull()
  })
  it('requires a complete policy for trial activation and preserves optional values', () => {
    const form = draft({ pricing: null, reserve_nano: '0', low_stock_nano: '0', sale_enabled: false,
      deposit_enabled: false, deposit_seconds: '600', deposit_min_nano: null, deposit_max_nano: null })
    expect(validate(form, false).error).toBeTruthy()
    Object.assign(form, { refresh_minutes: '3', quote_seconds: '30', max_age_seconds: '180', max_fee_toman: '100',
      min_profit_toman: '0', min_nano: '1', max_nano: '3', markup_toman: '۲۰۰۰', markup_bps: '5' })
    expect(validate(form, true).value).toMatchObject({
      pricing: { markup_toman: '2000', markup_bps: '0' }, deposit_min_nano: null, deposit_seconds: '600',
    })
    form.deposit_enabled = true
    expect(validate(form, true).error).toBeTruthy()
    form.deposit_min_nano = form.deposit_max_nano = '1'
    expect(validate(form, false).value?.pricing).toMatchObject({ markup_bps: '500', markup_toman: '0' })
    form.quote_seconds = '2147483648'
    expect(validate(form, false).error).toBeTruthy()
  })
})

describe('TON operations', () => {
  it('preserves the safety ceilings and accepts the smallest exact values', () => {
    for (const key of keys) {
      const cap = limits[key].cap
      expect(riskValue(key, riskDisplay(key, 1))).toBe('1')
      expect(riskValue(key, riskDisplay(key, cap))).toBe(String(cap))
      expect(riskValue(key, riskDisplay(key, cap + 1))).toBeNull()
      expect(riskValue(key, '0')).toBeNull()
    }
    expect(riskValue('slippage_pips', '۰٫۴۶۷۸')).toBe('4678')
    expect(riskValue('max_age_ms', '۴٫۹۹۹')).toBe('4999')
    expect(riskValue('spread_bps', '0.001')).toBeNull()
    expect(riskValue('jump_bps', '2.01')).toBeNull()
  })
  const form = { method: 'usdt' as const, other_toman: '0', source: 'SUP-4028', nano: '۴۰', usdt_micro: '۱۰۰', purchase_toman: '29100000',
    reference_toman: '290000', trade_toman: '72750', withdrawal_toman: '100000', conversion_toman: '7250', reason: 'آزمون' }
  it('counts each fee once and keeps reference difference out of the weighted cost', () => {
    const result = parseSupply(form)
    if ('error' in result) throw Error(result.error)
    const saved = result.value
    const costs = Object.fromEntries(supplyRows(saved))
    expect(costs['اختلاف هر تتر']).toBe('۱٬۰۰۰ تومان بیشتر')
    expect(costs['جمع بهای تامین']).toBe('۲۹٬۲۸۰٬۰۰۰ تومان')
    expect(costs['بهای هر TON']).toBe('۷۳۲٬۰۰۰ تومان')
    expect(Object.fromEntries(inventory({ nano: '10000000000', cost: '7000000', held: '0' }, saved)))
      .toMatchObject({ 'موجودی بعد از ثبت': '50 TON', 'میانگین جدید هر TON': '۷۲۵٬۶۰۰ تومان' })
    const dearer = Object.fromEntries(supplyRows({ ...saved, reference_toman: '292000' }))
    expect(dearer['اختلاف هر تتر']).toBe('۱٬۰۰۰ تومان کمتر')
    expect(dearer['جمع بهای تامین']).toBe(costs['جمع بهای تامین'])
  })
  it('rejects incomplete receipts and out-of-range amounts', () => {
    for (const values of [{ nano: '0' }, { usdt_micro: '0.0000001' }, { trade_toman: '' },
      { withdrawal_toman: '1.1' }, { reference_toman: '0' }, { purchase_toman: '9223372036854775807' }])
      expect(parseSupply({ ...form, ...values })).toHaveProperty('error')
    expect(parseSupply({ ...form, usdt_micro: '0.000001', nano: '0.000000001', trade_toman: '0' }))
      .toMatchObject({ value: { usdt_micro: '1', nano: '1', trade_toman: '0' } })
    for (const ref of ['XX', 'SUP 01', 'a'.repeat(65), 'تست', 'http://invalid']) expect(validReference(ref)).toBe(false)
    expect(validReference('SUP-4028_01')).toBe(true)
  })
})

describe('TON wallet changes', () => {
  it('sends only complete public testnet address candidates without trimming or rewriting', () => {
    const test = '0Q' + 'x'.repeat(46)
    expect(trialAddress(test)).toBe(true)
    for (const address of [test + ' ', '\u200f' + test, test + '\n', test.slice(1), 'EQ' + 'x'.repeat(46),
      'UQ' + 'x'.repeat(46), 'kQ' + 'x'.repeat(46), '0Q' + '+'.repeat(46), 'f'.repeat(64), 'word '.repeat(12)]) expect(trialAddress(address)).toBe(false)
  })
  it('fails closed for the wrong network and outstanding obligations', () => {
    const state: Wallets = { network: 'testnet', revision: '1', receive: null, sale: null,
      blocked: false, unknown: '0', reserved: '0', previous: [], history: [], signer_ready: false }
    expect(mayChange(state, 'receive')).toBe(false)
    state.receive = { role: 'receive', id: 'first', address: '0Q' + 'x'.repeat(46), version: '1',
      checked_at: null, cursor: '0', open: '0', late: '0', error: false }
    expect(mayChange(state, 'sale')).toBe(true)
    expect(mayChange({ ...state, network: 'production' }, 'receive')).toBe(false)
    for (const change of [{ reserved: '1' }, { unknown: '1' }, { blocked: true }]) {
      expect(mayChange({ ...state, ...change }, 'sale')).toBe(false)
      expect(mayChange({ ...state, ...change }, 'receive')).toBe(true)
    }
  })
})

describe('service settings', () => {
  const saved: ServiceSnapshot = {
    revision: '7', trial: true, has_key: true, value: {
      enabled: true, provider: 'trial-a', min_units: '1', max_units: '1', stock: '9007199254740993',
      unit_cost: '555', fee: '10', max_fee_toman: '15', min_profit_toman: '5',
      markup_bps: '375', markup_toman: '0', quote_seconds: '120', timeout_seconds: '5',
    },
  }
  it('keeps bigint amounts and converts Persian decimal percentages without floating point', () => {
    const form = serviceDraft(saved.value)
    expect(form.markup_bps).toBe('3.75')
    expect(validateService('stars', { ...form, markup_bps: '۳٫۷۵' }, false)).toEqual({ value: saved.value })
    expect(validateService('reaction', { ...form, markup_toman: '۴۳' }, true).value).toMatchObject({ markup_bps: '0', markup_toman: '43' })
    for (const change of [{ stock: '9223372036854775808' }, { markup_bps: '0.001' }, { fee: '16' },
      { min_units: '2' }, { quote_seconds: '2147483648' }, { timeout_seconds: '61' }]) {
      expect(validateService('boost', { ...form, ...change }, false).error).toBeTruthy()
    }
  })
  it('checks product constraints and surfaces key loss when switching routes', () => {
    const form = serviceDraft(saved.value)
    const stars = { ...form, provider: 'trial-b' as const, enabled: true, max_units: '10000000' }
    expect(validateService('stars', stars, false).error).toBeTruthy()
    expect(validateService('stars', { ...stars, min_units: '50' }, false).value).toBeTruthy()
    expect(validateService('premium', form, false).error).toBeTruthy()
    expect(validateService('premium', { ...form, max_units: '12' }, false).value).toBeTruthy()
    expect(validateService('gift', { ...form, max_units: '2' }, false).error).toBeTruthy()
    expect(serviceChanges(saved, { ...saved.value, provider: 'trial-b' }).map(row => row.label))
      .toEqual(['تامین‌کننده', 'کلید اتصال'])
  })
  it('accepts only known service routes', () => {
    expect(serviceLink('#services')).toEqual({ section: 'settings', service: 'stars' })
    expect(serviceLink('#services/boost/orders')).toEqual({ section: 'finance', service: 'boost' })
    for (const path of ['#services/foo', '#services/constructor', '#services/stars/pay', '#services/../orders']) {
      expect(serviceLink(path)).toBeUndefined()
    }
  })
})

describe('Fragment sales', () => {
  function validateAll(form: sales.Policy) {
    const parsed = structuredClone(form)
    for (const section of sales.keys(sales.sections))
      sales.applyPatch(parsed, section, sales.validate(form, section))
    return parsed
  }
  it('keeps independent direct prices exact and applies changes only to the reviewed section', () => {
    const original = report().value, form = sales.draft(original)
    expect(form.direct.premium_6.profit_bps).toBe('3.5')
    form.direct.reserve_nano = '۰٫۰۰۰۰۰۰۰۰۱'
    form.direct.low_nano = '۹۰۰۷۱۹۹٫۲۵۴۷۴۰۹۹۳'
    form.direct.stars.buffer_bps = '۰'
    form.direct.premium_6.profit_bps = '۳٫۲۵'
    form.products.premium.min_units = 'x'
    const result = report().value
    sales.applyPatch(result, 'direct', sales.validate(form, 'direct'))
    expect(result.direct.reserve_nano).toBe('1')
    expect(result.direct.low_nano).toBe('9007199254740993')
    expect(result.direct.stars.buffer_bps).toBe('0')
    expect(result.direct.premium_6.profit_bps).toBe('325')
    expect(result.direct.premium_3).toEqual(original.direct.premium_3)
    expect(result.direct.premium_12).toEqual(original.direct.premium_12)
    expect(result.products).toEqual(original.products)
    expect(sales.changes(original, result)).toHaveLength(4)
    for (const bad of ['0', '۱۴۴۱', '۰٫۵']) {
      form.direct.refresh_minutes = bad
      expect(() => sales.validate(form, 'direct')).toThrow(expect.objectContaining({ key: 'refresh_minutes' }))
    }
    form.direct.refresh_minutes = '۱'
    for (const bad of ['100.01', '0.001', '-1', '']) {
      form.direct.premium_3.buffer_bps = bad
      expect(() => sales.validate(form, 'direct')).toThrow(expect.objectContaining({ key: 'premium_3.buffer_bps' }))
    }
  })
  it('scopes the panel to trial owners and accepts only explicit order status links', () => {
    const session = owner()
    expect(availableSections(session)).not.toContain('sales')
    session.services_trial = true
    expect(availableSections(session)).toContain('sales')
    session.role = 'manager'
    expect(availableSections(session)).not.toContain('sales')
    const link = '#sales/' + salesId
    expect(sales.salesLink(link)).toEqual({ id: salesId, status: false })
    expect(sales.salesLink(link + '/status')).toEqual({ id: salesId, status: true })
    for (const bad of ['#sales/status', link + '/approve', link + '?status', link + '/status/../stop'])
      expect(sales.salesLink(bad)).toBeUndefined()
  })
  it('keeps exact nTON, decimal percent and old/new values across a policy change', () => {
    const value = report().value
    const draft = sales.draft(value)
    expect(validateAll(draft)).toEqual(value)
    draft.auto_nano = '۰٫۰۰۰۰۰۰۰۰۱'
    draft.products.giveaway_premium.markup_bps = '۲٫۲۵'
    const parsed = validateAll(draft)
    expect(parsed.auto_nano).toBe('1')
    expect(parsed.products.giveaway_premium.markup_bps).toBe('225')
    expect(sales.changes(value, parsed).map(c => [c.before, c.after])).toEqual([
      ['۱٫۱۱۱۱۱۱۱۱۱', '۰٫۰۰۰۰۰۰۰۰۱'], ['۵', '۲٫۲۵'],
    ])
    expect(sales.remainder('9007199254740993', '1')).toBe('9007199254740992')
    expect(sales.remainder('0', '1')).toBe('0')
  })
  it('parses only the reviewed section and ties each validation message to a field', () => {
    const form = sales.draft(report().value)
    form.failures = ''
    form.products.premium.min_units = 'x'
    form.drift_bps = '۰'
    expect(sales.validate(form, 'drift')).toEqual({ drift_bps: '0' })
    expect(sales.validate(form, 'limits')).toEqual(sales.sectionValue(report().value, 'limits'))
    for (const kind of sales.products.filter(k => k !== 'premium'))
      expect(sales.validate(form, kind)).toEqual(report().value.products[kind])
    for (const [section, field] of [['premium', 'min_units'], ['circuit', 'failures']] as const) {
      expect(() => sales.validate(form, section)).toThrow(expect.objectContaining({ key: field }))
    }
    form.products.premium.min_units = '0'
    form.products.premium.enabled = false
    expect(sales.validate(form, 'premium')).toMatchObject({ enabled: false, min_units: '0' })
  })
  it('rejects inconsistent caps, unsafe ranges and mixed profit modes', () => {
    const draft = sales.draft(report().value)
    for (const bad of [{ auto_nano: '4' }, { minute_nano: '2' }, { hour_nano: '4' }, { drift_bps: '100.01' },
      { warn_bps: '0' }, { failures: '0' }, { order_nano: '0.0000000001' }, { window_seconds: '2147483648' }]) {
      expect(() => validateAll({ ...draft, ...bad })).toThrow()
    }
    for (const [kind, bad] of [['stars', { min_units: '49' }], ['premium', { min_units: '7', max_units: '11' }],
      ['giveaway_stars', { max_units: '10001' }], ['giveaway_premium', { max_units: '24001' }],
      ['stars', { markup_toman: '1' }]] as const) {
      const form = structuredClone(draft)
      Object.assign(form.products[kind], bad)
      expect(() => validateAll(form)).toThrow()
    }
    draft.products.premium.enabled = false
    for (const field of sales.keys(sales.pricing)) draft.products.premium[field] = '0'
    expect(validateAll(draft).products.premium.enabled).toBe(false)
  })
  it('distinguishes direct TON procurement from USDT and never charges the reference difference twice', () => {
    const entry = { source: 'mock-01', method: 'usdt' as const, nano: '۱٫۲۳', purchase_toman: '201000',
      trade_toman: '100', withdrawal_toman: '50', conversion_toman: '150', other_toman: '100',
      reference_toman: '100000', usdt_micro: '۲٫۰۰۰۰۰۱' }
    const usdt = sales.parseSupply(entry)
    expect(usdt.nano).toBe('1230000000')
    expect(sales.supplyTotal(usdt)).toBe(201400n)
    expect(sales.difference(usdt)).toBe('۹۹۹٫۹ تومان')
    const ton = sales.parseSupply({ ...entry, method: 'ton' })
    expect(ton).toMatchObject({ reference_toman: '0', usdt_micro: '0', conversion_toman: '0' })
    expect(sales.supplyTotal(ton)).toBe(201250n)
    for (const bad of [{ source: '../test' }, { reference_toman: '0' }, { usdt_micro: '-1' }, { purchase_toman: '0' }])
      expect(() => sales.parseSupply({ ...entry, ...bad })).toThrow()
  })
})
