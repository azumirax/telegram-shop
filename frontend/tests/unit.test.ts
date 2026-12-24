import { describe, expect, it } from 'vitest'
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
