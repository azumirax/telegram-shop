import test from 'node:test'
import assert from 'node:assert/strict'
import { packages, periods, priceFor, normalize, parseQuantity, parseRecipient } from '../frontend/src/catalog.ts'

test('نمونه قیمت‌های نهایی با سناریوی مرجع و سود سه درصد', () => {
  assert.deepEqual(packages, [50,75,100,150,250,350,500,750,1000,1500,2500,5000,10000,25000,35000,50000,100000,150000,500000,1000000,5000000,10000000])
  for (const count of [...packages, 123]) assert.equal(priceFor('stars',count), count * 15 * 200 * 103 / 100)
  assert.equal(priceFor('stars',75),231750)
  assert.deepEqual(periods,[3,6,12])
  for (const [i, cents] of [1199,1599,2899].entries()) assert.equal(priceFor('premium',periods[i]), cents * 2000 * 103 / 100)
  for (const kind of ['gift','reaction','boost','unknown']) assert.throws(() => priceFor(kind,50))
  for (const n of [0,1,2,4,5,7,9,18,3.1]) assert.throws(() => priceFor('premium', n))
})

test('ارقام، مرزهای تعداد و نام کاربری مقصد', () => {
  assert.equal(normalize('۰9٣۴'),'0934')
  assert.equal(parseQuantity(' ۵٠ '),50)
  assert.equal(parseQuantity('۱۰۰۰۰۰۰۰'),10000000)
  for (const n of ['49','10000001','-55','', '50.5','۱٫۵','0x55','1e5','۵ ۶']) assert.equal(parseQuantity(n),null)
  assert.equal(parseRecipient(' @example_user '),'example_user')
  assert.equal(parseRecipient('A'.repeat(32)),'A'.repeat(32))
  for (const name of ['abcd','@@about','نام','x'.repeat(33),'aaa@bbb','example_','@3user','https://example.test']) assert.equal(parseRecipient(name),null)
})

test('نسخه اول آیکون‌ها، نشان، ترکیب لوگو و تصویر اصلی ثابت مانده‌اند', async () => {
  const { readFile } = await import('node:fs/promises')
  const { createHash } = await import('node:crypto')
  const assets = {
    'services.webp': '32c48f39db4d93ba662a8aed55d796dc66af2bc18aed5f0f8b894b49d88d6f59',
    'mark.svg': 'a4f984c8b63073252bf26c1e698894a4bfc2e2bfd4a1160e5f115ab0b0925731',
    'brand.svg': 'b10dc7847f5daef3adfa43e2b8a326c1eaa755b3b2735770ecf77be35ae42d3b',
    'hero.webp': '166ff619f1db9ddedca2c9223f984862b5a66662aeabf6f972bededca7ae0ad5',
  }
  for (const [file, checksum] of Object.entries(assets)) {
    const bytes = await readFile(new URL('../frontend/src/assets/'+file, import.meta.url))
    assert.equal(createHash('sha256').update(bytes).digest('hex'), checksum, file)
  }
})
