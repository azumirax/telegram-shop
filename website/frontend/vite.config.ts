import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { viteSingleFile } from 'vite-plugin-singlefile'

const notices = ['vue', '@lucide/vue', '@fontsource-variable/vazirmatn', '@fontsource-variable/estedad']
  .map(name => readFileSync('node_modules/' + name + '/LICENSE', 'utf8'))
  .join('\n\n')

export default defineConfig(({mode}) => {
  const live = mode === 'live'
  const seal = live ? readFileSync('src/enamad.html', 'utf8') : ''
  return {
    base: './',
    resolve: { alias: live ? [{ find: /^\.\.?\/storefront$/, replacement: resolve('src/live.ts') }] : [] },
    plugins: [
      vue(),
      viteSingleFile(),
      {
        name: 'starino-document',
        apply: 'build',
        transformIndexHtml(html) {
          const network = live ? "connect-src 'self'; " : ''
          const sealSource = live ? ' https://trustseal.enamad.ir/logo.aspx' : ''
          const policy = "default-src 'none'; " + network + "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:" + sealSource + "; font-src data:; form-action 'none'; base-uri 'none'"
          return html.replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="'+policy+'">')
            .replace('</noscript>', '</noscript>' + seal)
            .replace('</body>', '<!--\n'+notices+'\n-->\n</body>')
            .replace('<!--robots-->',live ? '' : '<meta name="robots" content="noindex,nofollow,noarchive">')
            .replace('<!--edition-->',live ? '' : ' · پیش‌نمایش')
        },
      },
    ],
    build: { target: 'es2022', outDir: live ? 'dist-live' : 'dist' },
  }
})
