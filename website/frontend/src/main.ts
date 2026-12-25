import { createApp } from 'vue'
import './style.css'
import App from './App.vue'
import mark from './assets/mark.svg?inline'

const icon = document.createElement('link')
icon.rel = 'icon'
icon.href = mark
document.head.append(icon)
createApp(App).mount('#app')
