// Assemble the vector lockups without requiring a local font.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { join } from 'node:path'

const dir = new URL('../frontend/src/assets/', import.meta.url)
const read = name => readFileSync(new URL(name+'.svg', dir), 'utf8').trim()
const place = (svg,x,y,w,h) => svg.replace('<svg ', `<svg x="${x}" y="${y}" width="${w}" height="${h}" `)
const svg = (w,h,body) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${h}">${body}</svg>`
const word = read('word')
const mark = read('mark')
const logo = svg(149,48,place(word,0,11,97,30)+place(mark,102,0,47,47))
writeFileSync(new URL('brand.svg',dir), logo)
if (process.argv[2]) {
  const root = process.argv[2]
  mkdirSync(root, { recursive:true })
  const save = (name, data) => writeFileSync(join(root, name+'.svg'), data)
  const light = data => data.replace('#1b1b38','#ffffff')
  save('Starino-light',logo)
  save('Starino-dark',light(logo))
  save('wordmark',word)
  save('wordmark-dark',light(word))
  save('mark', mark)
  save('profile',svg(96,96,'<rect width="96" height="96" rx="24" fill="#f1eeff"/>'+place(mark,12,11,72,72)))
}
