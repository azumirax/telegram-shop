import { readFileSync } from 'node:fs'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { viteSingleFile } from 'vite-plugin-singlefile'

const notices = ['vue', '@lucide/vue', '@fontsource-variable/vazirmatn', '@fontsource-variable/estedad']
  .map(name => readFileSync('node_modules/' + name + '/LICENSE', 'utf8'))
  .join('\n\n')

export default defineConfig({
  base: './',
  plugins: [
    vue(),
    viteSingleFile(),
    {
      name: 'private-offline-preview',
      apply: 'build',
      transformIndexHtml(html) {
        const policy = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; form-action 'none'; base-uri 'none'"
        return html.replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="'+policy+'">')
          .replace('</body>', '<!--\n'+notices+'\n-->\n</body>')
      },
    },
  ],
  build: { target: 'es2022' },
})
