import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: 'e2e',
  timeout: 18000,
  expect: { timeout: 6000 },
  workers: 2,
  use: { baseURL: 'http://127.0.0.1:17181', serviceWorkers: 'block', screenshot: 'only-on-failure' },
  webServer: {
    command: 'pnpm exec vite preview --outDir unpackage/dist/build/web --host 127.0.0.1 --port 17181 --strictPort',
    url: 'http://127.0.0.1:17181',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'phone', use: { browserName: 'chromium', viewport: { width: 390, height: 844 } } },
    { name: 'mobile', use: { browserName: 'webkit', viewport: { width: 375, height: 812 }, hasTouch: true,
      isMobile: true, userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1' } },
  ],
})
