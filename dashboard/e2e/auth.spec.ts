// Hosting: sign-in, a wrong token, sign-out, and a viewer who can watch but not act.
import { expect, test, type Page } from '@playwright/test'
import { AS_OPERATOR, OPERATOR, VIEWER } from './tokens'

test.use({ storageState: { cookies: [], origins: [] } })      // start signed out

let errors: string[] = []
test.beforeEach(async ({ page, request }) => {
  await request.post('/api/control', { data: { action: 'reset', seed: 1, controller: 'BIOHIVE' }, headers: AS_OPERATOR })
  errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  page.on('console', (m) => {
    if (m.type() === 'error' && !m.text().startsWith('Failed to load resource')) errors.push(m.text())
  })
})
test.afterEach(() => expect(errors).toEqual([]))

async function signIn(page: Page, token: string) {
  await page.goto('/')
  await page.getByLabel('Access token').fill(token)
  await page.getByRole('button', { name: 'Sign in' }).click()
}

test('the dashboard asks for a token, refuses a wrong one, and signs out', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible()
  expect((await page.request.get('/api/state')).status()).toBe(401)

  await signIn(page, 'not-the-token-0123456789')
  await expect(page.getByRole('alert')).toHaveText('wrong token')

  await signIn(page, OPERATOR)
  await expect(page.getByRole('button', { name: 'Stop all' })).toBeVisible()
  await page.getByRole('tab', { name: 'Events' }).click()
  await expect(page.getByText('live', { exact: true })).toBeVisible()      // the feed's WebSocket carries the session
  await page.reload()                                          // the session survives a reload
  await expect(page.getByRole('button', { name: 'Stop all' })).toBeVisible()

  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible()
  expect((await page.request.get('/api/state')).status()).toBe(401)
})

test('a viewer watches the floor but has no controls, and the API refuses its actions', async ({ page }) => {
  await signIn(page, VIEWER)
  await expect(page.getByText('View only')).toBeVisible()
  await expect(page.getByRole('img', { name: 'Warehouse floor map' })).toBeVisible()
  for (const name of ['Stop all', 'New order', 'Pause', 'Resume']) {
    await expect(page.getByRole('button', { name })).toHaveCount(0)
  }
  await expect(page.getByRole('tab', { name: 'Controls' })).toHaveCount(0)
  await page.getByRole('tab', { name: 'Events' }).click()
  await expect(page.getByRole('tab', { name: 'Events' })).toHaveAttribute('data-state', 'active')
  expect((await page.request.post('/api/orders/random?n=1')).status()).toBe(403)
  expect((await page.request.post('/api/safety/stop', { data: { scope: 'ALL' } })).status()).toBe(403)
})
