import { defineConfig, devices } from '@playwright/test'

// End-to-end tests: the built dashboard (dist/) served by the real API, one simulation shared by all tests,
// so they run one at a time and each starts from a reset. Run with `npm run test:e2e` (it builds first).
// BIOHIVE_PYTHON points at the Python that has requirements.txt installed (default: python).
const PORT = 8010

export default defineConfig({
  testDir: './e2e',
  workers: 1,
  fullyParallel: false,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    viewport: { width: 1440, height: 900 },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: `${process.env.BIOHIVE_PYTHON ?? 'python'} -m uvicorn biohive_api.server:app --host 127.0.0.1 --port ${PORT}`,
    cwd: '..',
    url: `http://127.0.0.1:${PORT}/api/state`,
    reuseExistingServer: false,
    timeout: 60_000,
    stdout: 'ignore',
    stderr: 'pipe',
  },
})
