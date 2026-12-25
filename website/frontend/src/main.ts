import { initialize } from './storefront'
import { createApp } from 'vue'
import './style.css'
import App from './App.vue'
import mark from './assets/mark.svg?inline'

const icon = document.createElement('link')
icon.rel = 'icon'
icon.href = mark
document.head.append(icon)
async function start() {
  try { await initialize() }
  catch {
    document.querySelector('#app')!.textContent = 'دریافت اطلاعات ممکن نشد. صفحه را دوباره بارگذاری کنید.'
    return
  }
  createApp(App).mount('#app')
}
void start()
