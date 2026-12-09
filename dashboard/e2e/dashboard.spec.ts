// End-to-end: every operator action in the dashboard, against the real API and simulation.
import { expect, test, type APIRequestContext, type Page } from '@playwright/test'
import { AS_OPERATOR } from './tokens'

type Worker = { id: string; zone: string; alive: boolean; halted: string | null }
type State = {
  system: { sim_time: number; paused: boolean; speed: number; seed: number; controller: string; ledger_available: boolean
            coordinator_alive: boolean; bus_loss: number; bus_delay_s: number; invariant_violations: number }
  workers: Worker[]
  zones: { zone: string; alive: boolean }[]
  aisles: Record<string, { blocked: boolean; forced: boolean }>
  orders: { order_id: string; status: string }[]
  stops: { stop_key: string }[]
}

const post = async (request: APIRequestContext, path: string, data?: unknown) => {
  const r = await request.post(path, { data, headers: AS_OPERATOR })
  expect(r.ok(), `${path}: ${r.status()} ${await r.text()}`).toBeTruthy()
  return r.json()
}
const state = async (request: APIRequestContext): Promise<State> => (await request.get('/api/state', { headers: AS_OPERATOR })).json()
const order = (request: APIRequestContext, sku = 'SKU-101', quantity = 1) =>
  post(request, '/api/orders', { lines: [{ sku, quantity }], priority: 'NORMAL' })

async function pick(page: Page, label: string, option: string) {
  await page.getByRole('combobox', { name: label, exact: true }).click()
  await page.getByRole('option', { name: option, exact: true }).click()
}
const tab = (page: Page, name: string) => page.getByRole('tab', { name }).click()
const toast = (page: Page, text: string | RegExp) => expect(page.locator('[data-sonner-toast]').filter({ hasText: text }).first()).toBeVisible()

// Every test starts from a fresh run of seed 1 at 10x, and fails on any uncaught page error.
let errors: string[] = []
test.beforeEach(async ({ page, request }) => {
  await post(request, '/api/control', { action: 'reset', seed: 1, controller: 'BIOHIVE' })
  await post(request, '/api/control', { action: 'resume' })
  await post(request, '/api/control', { action: 'speed', speed: 10 })
  await post(request, '/api/control', { action: 'arrivals', per_min: 0 })
  errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  page.on('console', (m) => {
    if (m.type() === 'error' && !m.text().startsWith('Failed to load resource')) errors.push(m.text())
  })
  await page.goto('/')
  await expect(page.getByText('BioHive', { exact: true })).toBeVisible()
})
test.afterEach(async ({ request }) => {
  expect(errors, 'uncaught errors in the page').toEqual([])
  expect((await state(request)).system.invariant_violations, 'ledger invariant violations').toBe(0)
})

test('loads the floor, workers and live clock', async ({ page, request }) => {
  const map = page.getByRole('img', { name: 'Warehouse floor map' })
  await expect(map).toBeVisible()
  await expect(map.locator('g.cursor-pointer title').filter({ hasText: /\((HUMAN|AMR)\)/ })).toHaveCount(16)
  const t0 = (await state(request)).system.sim_time
  await expect.poll(async () => (await state(request)).system.sim_time).toBeGreaterThan(t0 + 5)
  for (const name of ['Work', 'Zones', 'Events', 'Decisions', 'Controls', 'KPIs']) await expect(page.getByRole('tab', { name })).toBeVisible()
})

test('an order from the dialog is picked to ready', async ({ page, request }) => {
  await page.getByRole('button', { name: 'New order' }).click()
  await page.getByRole('radio', { name: 'URGENT' }).click()
  await page.getByRole('button', { name: 'Add line' }).click()
  await pick(page, 'SKU 2', (await page.getByRole('combobox', { name: 'SKU 2' }).textContent()) ?? '')
  await page.getByRole('button', { name: 'Submit order' }).click()
  await toast(page, 'WEB-0001 accepted')
  await expect(page.getByRole('cell', { name: 'WEB-0001', exact: true })).toBeVisible()
  await expect.poll(async () => (await state(request)).orders.find((o) => o.order_id === 'WEB-0001')?.status,
                    { timeout: 30_000 }).toBe('READY_FOR_DISPATCH')
})

test('an order larger than the stock is rejected with its reason', async ({ page, request }) => {
  const layout = await (await request.get('/api/layout', { headers: AS_OPERATOR })).json()
  const p = layout.products.find((x: { available: number }) => x.available > 0 && x.available < 50)
  test.skip(!p, 'every SKU has 50 or more in stock')
  await page.getByRole('button', { name: 'New order' }).click()
  await page.getByRole('combobox', { name: 'SKU 1' }).click()
  await page.getByRole('option', { name: new RegExp(`^${p.sku} `) }).click()
  await page.getByRole('spinbutton', { name: 'Quantity 1' }).fill('50')
  await page.getByRole('button', { name: 'Submit order' }).click()
  await toast(page, 'rejected')
})

test('cancel an order from the table', async ({ page, request }) => {
  await post(request, '/api/control', { action: 'pause' })
  await order(request)
  await page.getByRole('button', { name: 'Cancel WEB-0001' }).click()
  await toast(page, 'Cancelled WEB-0001')
  await expect.poll(async () => (await state(request)).orders[0].status).toBe('CANCELLED')
})

test('random orders, arrivals and the order filter', async ({ page, request }) => {
  await tab(page, 'Controls')
  await page.getByRole('button', { name: '+10 random' }).click()
  await toast(page, '10 random orders')
  await page.getByLabel('Random orders / min').fill('30')
  await page.getByRole('button', { name: 'Apply' }).click()
  await expect.poll(async () => (await state(request)).orders.length, { timeout: 30_000 }).toBeGreaterThan(10)
  await tab(page, 'Work')
  await page.getByRole('radio', { name: 'All' }).click()
  await page.getByPlaceholder('Filter…').fill('WEB-0003')
  await expect(page.getByRole('row')).toHaveCount(2)              // header + the one match
})

test('pause, step, resume and speed', async ({ page, request }) => {
  await page.getByRole('button', { name: 'Pause' }).click()
  await expect.poll(async () => (await state(request)).system.paused).toBe(true)
  const t = (await state(request)).system.sim_time
  await page.getByRole('button', { name: 'Step one tick' }).click()
  await expect.poll(async () => (await state(request)).system.sim_time).toBe(t + 1)
  await page.getByRole('button', { name: 'Resume' }).click()
  await expect.poll(async () => (await state(request)).system.sim_time).toBeGreaterThan(t + 3)
  await page.getByRole('radio', { name: '20×' }).click()
  await expect.poll(async () => (await state(request)).system.speed).toBe(20)
})

test('reset with a seed and another controller', async ({ page, request }) => {
  await order(request)
  await tab(page, 'Controls')
  await page.getByLabel('Message loss').fill('0.3')
  await page.getByRole('button', { name: 'Set' }).first().click()
  await expect(page.locator('header').getByText('loss 30%')).toBeVisible()
  await page.getByLabel('Seed').fill('3')
  await pick(page, 'Controller', 'B3_NO_COOP')
  await page.getByRole('button', { name: 'Reset' }).click()
  await expect(page.locator('header').getByText('B3_NO_COOP')).toBeVisible()
  const s = await state(request)
  expect([s.system.seed, s.system.controller, s.orders.length]).toEqual([3, 'B3_NO_COOP', 0])
  await expect(page.getByLabel('Message loss')).toHaveValue('0')     // the fault inputs follow the fresh run
})

for (const controller of ['B1_GREEDY', 'B2_OPTIMIZER', 'B3_NO_COOP']) {
  test(`orders complete under the ${controller} baseline`, async ({ page, request }) => {
    await post(request, '/api/control', { action: 'reset', seed: 2, controller })
    await expect(page.locator('header').getByText(controller)).toBeVisible()
    for (const sku of ['SKU-101', 'SKU-205', 'SKU-310']) await order(request, sku, 1)
    await expect.poll(async () => (await state(request)).orders.filter((o) => o.status === 'READY_FOR_DISPATCH').length,
                      { timeout: 40_000 }).toBe(3)
  })
}

test('fault injection: worker, zone agent, aisle, coordinator, database, bus', async ({ page, request }) => {
  await tab(page, 'Controls')
  const w = async (id: string) => (await state(request)).workers.find((x) => x.id === id)!

  await pick(page, 'Worker', 'W1')
  await page.getByRole('button', { name: 'Make unavailable' }).click()
  await expect.poll(async () => (await w('W1')).alive).toBe(false)
  await page.getByRole('button', { name: 'Restore' }).click()
  await expect.poll(async () => (await w('W1')).alive).toBe(true)

  await pick(page, 'Zone', 'C')
  await page.getByRole('button', { name: 'Disconnect zone agent' }).click()
  await expect.poll(async () => (await state(request)).zones.find((z) => z.zone === 'C')!.alive).toBe(false)
  await tab(page, 'Zones')
  await expect(page.getByText('Agent offline: last known values.')).toBeVisible()
  await tab(page, 'Controls')
  await expect(page.getByRole('combobox', { name: 'Zone', exact: true })).toHaveText('C')     // the pick survived the tab switch
  await page.getByRole('button', { name: 'Reconnect zone agent' }).click()
  await expect.poll(async () => (await state(request)).zones.find((z) => z.zone === 'C')!.alive).toBe(true)

  await pick(page, 'Aisle', 'B-02')
  await page.getByRole('button', { name: 'Block', exact: true }).click()
  await expect.poll(async () => (await state(request)).aisles['B-02'].blocked).toBe(true)
  await page.getByRole('button', { name: 'Unblock' }).click()
  await expect.poll(async () => (await state(request)).aisles['B-02'].blocked).toBe(false)
  await page.getByRole('button', { name: 'Force congestion' }).click()
  await expect.poll(async () => (await state(request)).aisles['B-02'].forced).toBe(true)
  await page.getByRole('button', { name: 'Clear congestion' }).click()
  await expect.poll(async () => (await state(request)).aisles['B-02'].forced).toBe(false)

  await page.getByRole('button', { name: 'Disconnect coordinator' }).click()
  await expect(page.locator('header').getByText('coordinator down')).toBeVisible()
  await page.getByRole('button', { name: 'Reconnect coordinator' }).click()
  await expect(page.locator('header').getByText(/coordinator (normal|autonomous)/)).toBeVisible()

  await page.getByRole('button', { name: 'Take database down' }).click()
  await expect(page.locator('header').getByText('ledger down')).toBeVisible()
  await page.getByRole('button', { name: 'Bring database up' }).click()
  await expect(page.locator('header').getByText('ledger', { exact: true })).toBeVisible()

  await pick(page, 'Partition zone 1', 'A')
  await pick(page, 'Partition zone 2', 'C')
  await page.getByRole('button', { name: 'Partition network' }).click()
  await expect(page.locator('header').getByText('partitioned A-C')).toBeVisible()
  await page.getByRole('button', { name: 'Heal partition' }).click()
  await expect(page.locator('header').getByText(/partitioned/)).toBeHidden()

  await page.getByRole('button', { name: 'Hide stock' }).click()
  await toast(page, /missing at/)

  await page.getByLabel('Message loss').fill('0.5')
  await page.getByRole('button', { name: 'Set' }).first().click()
  await expect(page.locator('header').getByText('loss 50%')).toBeVisible()
  await page.getByLabel('Message loss').fill('0')
  await page.getByRole('button', { name: 'Set' }).first().click()
  await expect(page.locator('header').getByText('loss 50%')).toBeHidden()
  await page.getByLabel('Delay (s)').fill('2')
  await page.getByRole('button', { name: 'Set' }).nth(1).click()
  await expect.poll(async () => (await state(request)).system.bus_delay_s).toBe(2)
})

test('an out-of-range fault is refused and nothing is published', async ({ page }) => {
  await tab(page, 'Controls')
  await page.getByLabel('Message loss').fill('5')
  await page.getByRole('button', { name: 'Set' }).first().click()
  await toast(page, /failed/)
})

test('safety stop and clear: zone, aisle, resource', async ({ page, request }) => {
  for (const sku of ['SKU-101', 'SKU-205', 'SKU-310']) await order(request, sku, 2)
  await tab(page, 'Controls')
  const keys = async () => (await state(request)).stops.map((s) => s.stop_key)

  await page.getByLabel('Reason').fill('SPILL')
  await pick(page, 'Target', 'A')
  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  await expect.poll(keys).toEqual(['ZONE-A'])
  await expect(page.getByRole('img', { name: 'Warehouse floor map' }).getByText('Zone A · STOP')).toBeVisible()
  await expect.poll(async () => (await state(request)).workers.filter((w) => w.zone === 'A').every((w) => w.halted)).toBe(true)
  await page.getByRole('listitem').filter({ hasText: 'ZONE A' }).getByRole('button', { name: 'Clear' }).click()
  await expect.poll(keys).toEqual([])
  await expect.poll(async () => (await state(request)).workers.filter((w) => w.zone === 'A').some((w) => w.halted)).toBe(false)

  await pick(page, 'Scope', 'AISLE')
  await pick(page, 'Target', 'C-02')
  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  await expect.poll(keys).toEqual(['AISLE-C-02'])
  await expect.poll(async () => (await state(request)).aisles['C-02'].blocked).toBe(true)
  await page.getByRole('listitem').filter({ hasText: 'AISLE C-02' }).getByRole('button', { name: 'Clear' }).click()
  await expect.poll(keys).toEqual([])
  await expect.poll(async () => (await state(request)).aisles['C-02'].blocked).toBe(false)

  await pick(page, 'Scope', 'RESOURCE')
  await pick(page, 'Target', 'W5')
  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  await expect.poll(async () => (await state(request)).workers.find((w) => w.id === 'W5')!.halted).toBeTruthy()
  await page.getByRole('listitem').filter({ hasText: 'RESOURCE W5' }).getByRole('button', { name: 'Clear' }).click()
  await expect.poll(async () => (await state(request)).workers.find((w) => w.id === 'W5')!.halted).toBeNull()
})

test('stop all from the header halts everyone, and clears', async ({ page, request }) => {
  await order(request)
  await page.getByRole('button', { name: 'Stop all' }).click()
  await expect(page.getByRole('button', { name: 'Clear all-stop' })).toBeVisible()
  await expect.poll(async () => (await state(request)).workers.every((w) => w.halted)).toBe(true)
  await page.getByRole('button', { name: 'Clear all-stop' }).click()
  await expect(page.getByRole('button', { name: 'Stop all' })).toBeVisible()
  await expect.poll(async () => (await state(request)).workers.some((w) => w.halted)).toBe(false)
})

test('a stop lost on the bus is reported, not claimed', async ({ page, request }) => {
  await post(request, '/api/commands', { command: 'SET_MESSAGE_LOSS', params: { loss: 1 } })
  await tab(page, 'Controls')
  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  await toast(page, /lost on the bus/)
  await page.waitForTimeout(1500)
  expect((await state(request)).stops).toEqual([])
})

test('a stop sent while the database is down is pending, then applies', async ({ page, request }) => {
  await post(request, '/api/commands', { command: 'DATABASE_DOWN' })
  await tab(page, 'Controls')
  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  await toast(page, /not yet in effect/)
  await post(request, '/api/commands', { command: 'DATABASE_UP' })
  await expect.poll(async () => (await state(request)).stops.map((s) => s.stop_key)).toEqual(['ZONE-A'])
})

test('task detail shows history and decisions', async ({ page, request }) => {
  await order(request)
  await expect.poll(async () => (await state(request)).orders[0].status, { timeout: 30_000 }).toBe('READY_FOR_DISPATCH')
  await page.getByRole('radio', { name: /Tasks/ }).click()
  await page.getByRole('radio', { name: 'All' }).click()
  await page.getByRole('cell', { name: /^TASK-/ }).first().click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByText('History')).toBeVisible()
  await expect(dialog.getByText('COMPLETED').first()).toBeVisible()
  await expect(dialog.getByText('ASSIGN').first()).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
})

test('events feed, filters and freeze; decisions; KPIs', async ({ page, request }) => {
  await order(request)
  await tab(page, 'Events')
  await expect(page.getByText('live', { exact: true })).toBeVisible()
  await page.getByPlaceholder('Search events…').fill('ORDER_ACCEPTED')
  await expect(page.getByText('ORDER_ACCEPTED').first()).toBeVisible()
  await page.getByRole('button', { name: 'Freeze' }).click()
  await expect(page.getByRole('button', { name: 'Resume' }).last()).toBeVisible()
  await tab(page, 'Decisions')
  await expect(page.getByText('ASSIGN').first()).toBeVisible()
  await tab(page, 'KPIs')
  await expect(page.getByText('Order time p50')).toBeVisible()
  await expect.poll(async () => (await (await request.get('/api/kpis', { headers: AS_OPERATOR })).json()).orders).toBe(1)
})

test('3D view: toggles, labels every zone, is remembered, and back to 2D', async ({ page }) => {
  await page.getByRole('radio', { name: '3D' }).click()
  await expect(page.locator('canvas')).toBeVisible()
  for (const z of ['A', 'B', 'C', 'D']) await expect(page.getByText(`Zone ${z}`, { exact: true })).toBeVisible()
  await expect(page.getByText('W1', { exact: true })).toBeVisible()
  await page.reload()
  await expect(page.locator('canvas')).toBeVisible()
  await page.getByRole('radio', { name: '2D' }).click()
  await expect(page.getByRole('img', { name: 'Warehouse floor map' })).toBeVisible()
  await expect(page.locator('canvas')).toHaveCount(0)
})

test('3D view shows a safety stop', async ({ page, request }) => {
  await page.getByRole('radio', { name: '3D' }).click()
  await post(request, '/api/safety/stop', { scope: 'ZONE', target: 'D', reason: 'SPILL' })
  await expect(page.getByText('Zone D · STOP')).toBeVisible()
  await post(request, '/api/safety/stop', { scope: 'ALL' })
  await expect(page.getByText('SAFETY STOP · ALL')).toBeVisible()
})

test('theme toggle', async ({ page }) => {
  const dark = () => page.evaluate(() => document.documentElement.classList.contains('dark'))
  const before = await dark()
  await page.getByRole('button', { name: 'Toggle theme' }).click()
  await expect.poll(dark).toBe(!before)
})

test('API unreachable shows a warning, and recovers', async ({ page }) => {
  await page.route('**/api/state', (r) => r.abort())
  await expect(page.getByText('The API is unreachable')).toBeVisible()
  await page.unroute('**/api/state')
  await expect(page.getByText('The API is unreachable')).toBeHidden()
})

test('narrow screen: everything reachable, no sideways scroll', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('button', { name: 'Stop all' })).toBeVisible()
  await expect(page.getByRole('img', { name: 'Warehouse floor map' })).toBeVisible()
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflow).toBeLessThanOrEqual(1)
})
