// Signs in once through the real form; the dashboard tests reuse the session cookie.
import { expect, test as setup } from '@playwright/test'
import { OPERATOR } from './tokens'

setup('sign in as operator', async ({ page }) => {
  await page.goto('/')
  await page.getByLabel('Access token').fill(OPERATOR)
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('button', { name: 'Stop all' })).toBeVisible()
  await page.context().storageState({ path: 'e2e/.auth/operator.json' })
})
