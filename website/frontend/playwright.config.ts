import { defineConfig } from '@playwright/test'
import { existsSync } from 'node:fs'

const executablePath = process.env.CHROMIUM_PATH ||
  (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : undefined)

export default defineConfig({
  testDir: './tests',
  workers: 2,
  timeout: 100_000,
  expect: { timeout: 8_000 },
  use: {
    baseURL: 'http://127.0.0.1:4179',
    launchOptions: { executablePath },
    locale: 'fa-IR',
    reducedMotion: 'reduce',
    actionTimeout: 9_000,
  },
  webServer: {
    command: 'python3 -m http.server 4179 --bind 127.0.0.1 --directory dist',
    url: 'http://127.0.0.1:4179/',
  },
  projects: [
    { name: 'desktop', use: { viewport: { width: 1440, height: 960 } } },
    { name: 'mobile', use: { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true } },
    { name: 'tablet', use: { viewport: { width: 820, height: 1024 }, hasTouch: true } },
    { name: 'small', use: { viewport: { width: 320, height: 700 }, isMobile: true, hasTouch: true } },
  ],
})
