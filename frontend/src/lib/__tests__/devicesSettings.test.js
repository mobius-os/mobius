// Settings › Devices and Shared Möbius in Chromium, over made-up data
// (devicesSettings.fixture.jsx): the owner's overview row and its badge,
// a shared-browser guest who never sees or reads them, the deep links, the
// lists polled only while their page is open, and a confirmed Stop.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openFixture } = await mountedFixture('devicesSettings.fixture.jsx')
const PHONE = { viewport: { width: 390, height: 844 } }

// The whole Settings screen is a lot for Vite to prepare the first time, so
// the first page may open a second time once its modules are ready.
let prepared = false
function open(query, context) {
  if (prepared) return openFixture(query, context)
  prepared = true
  return openFixture(query, context).catch(() => openFixture(query, context))
}

const connectReads = page => page.evaluate(() => window.__requests.filter(request => request.includes('/api/connect/')))
const row = (page, title) => page.locator('.settings-item', { has: page.locator('.settings-item__title', { hasText: new RegExp(`^${title}$`) }) })

test('Shared Möbius sits inside Devices, whose overview badge counts both', { skip }, async () => {
  const page = await open({}, PHONE)
  const devices = row(page, 'Devices')
  const shared = row(page, 'Shared Möbius')
  await devices.getByText('4 devices · 2 online').waitFor()
  await devices.getByText('2 need you').waitFor()
  assert.equal(await shared.count(), 0)
  await devices.click()
  await shared.getByText('2 people have access · 2 shared with you').waitFor()
  assert.equal(await shared.locator('.settings-badge').textContent(), '1 needs you')
  // It opens a page, so it carries no arrow.
  assert.equal(await shared.locator('.settings-item__chevron').count(), 0)
})

test('a shared-browser guest never sees Devices and reads none of its lists', { skip }, async () => {
  const page = await open({ guest: 1 }, PHONE)
  await page.getByText('Colors and layout').waitFor()
  assert.equal(await row(page, 'Devices').count(), 0)
  // Only the guest's own sign-in reaches the Connect routes.
  assert.deepEqual(await connectReads(page), ['POST /api/connect/browser-access/session'])
})

test('a deep link opens Devices, and leaving it stops its polling', { skip }, async () => {
  const page = await open({ settings: 'devices' })
  await page.getByRole('heading', { name: 'Devices' }).waitFor()
  await page.getByRole('heading', { name: 'Devices you control' }).waitFor()
  await page.getByRole('heading', { name: 'Who has access to your Möbius' }).waitFor()
  await page.waitForTimeout(2000)
  const hostReads = async () => (await connectReads(page)).filter(request => request === 'GET /api/connect/hosts').length
  assert.ok(await hostReads() >= 2, 'a running command is polled while the page is open')

  await page.getByRole('button', { name: 'Settings' }).first().click()
  await row(page, 'Devices').waitFor()
  await page.waitForTimeout(500)
  const left = await hostReads()
  await page.waitForTimeout(4000)
  assert.equal(await hostReads(), left)
})

test('the Shared Möbius row and its deep link open its page, and Back returns to Devices', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await row(page, 'Shared Möbius').click()
  await page.getByRole('heading', { name: 'Shared Möbius' }).waitFor()
  await page.getByRole('heading', { name: 'People with access' }).waitFor()
  await page.getByRole('heading', { name: 'Shared with me' }).waitFor()

  const linked = await open({ settings: 'shared-mobius' }, PHONE)
  await linked.getByRole('heading', { name: 'Shared Möbius' }).waitFor()
  await linked.getByText('morgan-demo').waitFor()
  await linked.getByRole('button', { name: 'Back to Devices' }).click()
  await linked.getByRole('heading', { name: 'Who has access to your Möbius' }).waitFor()
})

test('Stop runs only once the owner confirms it', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await page.getByRole('button', { name: /Studio workstation/ }).click()
  await page.getByRole('button', { name: 'Commands', exact: true }).click()
  const cancels = async () => (await connectReads(page)).filter(request => request.endsWith('/commands/c_build/cancel'))

  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  const dialog = page.getByRole('alertdialog', { name: 'Stop this command?' })
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  await dialog.waitFor({ state: 'detached' })
  assert.deepEqual(await cancels(), [])

  await page.getByRole('button', { name: 'Stop', exact: true }).click()
  await dialog.getByRole('button', { name: 'Stop', exact: true }).click()
  await dialog.waitFor({ state: 'detached' })
  assert.deepEqual(await cancels(), ['POST /api/connect/hosts/h_0000000000000001/commands/c_build/cancel'])
})

test("a device's commands stay hidden until the owner opens them", { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await page.getByRole('button', { name: /Studio workstation/ }).click()
  const commands = page.getByRole('button', { name: 'Commands', exact: true })
  await commands.waitFor()
  assert.equal(await page.getByText('Build the website').count(), 0)
  assert.equal(await page.getByText('Run the unit tests').count(), 0)
  await commands.click()
  await page.getByText('Build the website').waitFor()
  await page.getByText('Run the unit tests').waitFor()
  await page.getByText('Ran out of time').waitFor()
  await commands.click()
  assert.equal(await page.getByText('Run the unit tests').count(), 0)
})

test('Full access is given only once the owner confirms it', { skip }, async () => {
  const page = await open({ settings: 'shared-mobius' }, PHONE)
  const changes = async () => (await connectReads(page)).filter(request => request.startsWith('PATCH '))
  const full = page.getByRole('switch', { name: 'Full access for morgan-demo' })

  await full.click()
  const dialog = page.getByRole('alertdialog', { name: 'Give morgan-demo full access?' })
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  await dialog.waitFor({ state: 'detached' })
  assert.deepEqual(await changes(), [])
  assert.equal(await full.getAttribute('aria-checked'), 'false')

  await full.click()
  await dialog.getByRole('button', { name: 'Give full access' }).click()
  await dialog.waitFor({ state: 'detached' })
  assert.deepEqual(await changes(), ['PATCH /api/connect/browser-access/g_morgan_000000000000000001'])
})

// 412px is a common phone, and wider than the 400px rule that stacks buttons.
test('names keep their width beside two controls on a 412px phone', { skip }, async () => {
  const page = await open({ settings: 'shared-mobius' }, { viewport: { width: 412, height: 915 } })
  const under = async item => {
    const body = await item.locator('.settings-item__body').boundingBox()
    const controls = await item.locator('.settings-item__trail').boundingBox()
    return controls.y >= body.y + body.height
  }
  await row(page, 'morgan-demo').waitFor()
  assert.ok(await under(row(page, 'morgan-demo')), 'People with access')
  const shared = page.locator('section', { has: page.getByRole('heading', { name: 'Shared with me' }) })
  const instance = shared.locator('.settings-item', { has: page.locator('.settings-item__trail') }).first()
  await instance.waitFor()
  assert.ok(await under(instance), 'Shared with me')
})
