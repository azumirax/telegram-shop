import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const snippet = readFileSync(new URL('../frontend/src/enamad.html', import.meta.url), 'utf8').trim()
const query = '?id=9471123&Code=hjDIpeclEFNFDdOjUoWnSDlE3jF1WuJV'
export const sealImage = 'https://trustseal.enamad.ir/logo.aspx' + query
export const sealLink = 'https://trustseal.enamad.ir/' + query

export async function checkSeal(page, response) {
  const html = await response.text()
  assert.equal(html.split(snippet).length, 2)
  assert.ok(!html.includes('name="enamad"'))
  const link = page.locator('footer #trust-seal a')
  assert.equal(await page.locator('#trust-seal').count(), 1)
  assert.equal(await link.getAttribute('href'), sealLink)
  assert.equal(await link.getAttribute('target'), '_blank')
  assert.equal(await link.getAttribute('rel'), null)
  assert.equal(await link.getAttribute('referrerpolicy'), 'origin')
  const image = link.locator('img')
  assert.equal(await image.getAttribute('src'), sealImage)
  assert.equal(await image.getAttribute('referrerpolicy'), 'origin')
  assert.equal(await image.getAttribute('code'), new URL(sealLink).searchParams.get('Code'))
  assert.ok(await link.isVisible())
  const box = await link.boundingBox()
  assert.ok(box.width >= 44 && box.height >= 44 && box.x >= 0 && box.x + box.width <= page.viewportSize().width)
}
