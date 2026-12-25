import { connected, loadCatalog } from './localApi'
import { initializeSession } from './session'
import { createApp } from 'vue'
import './style.css'
import App from './App.vue'
import mark from './assets/mark.svg?inline'

const icon = document.createElement('link')
icon.rel = 'icon'
icon.href = mark
document.head.append(icon)
async function start() {
  if (connected) {
    if (location.pathname !== '/') {
      history.replaceState(null, '', '/'+(location.hash || '#'+location.pathname))
    }
    try { await Promise.all([loadCatalog(), initializeSession()]) }
    catch {
      document.querySelector('#app')!.textContent = 'دریافت اطلاعات ممکن نشد. صفحه را دوباره بارگذاری کنید.'
      return
    }
  }
  createApp(App).mount('#app')
}
void start()
