// Settings › Devices and Shared Möbius in Chromium, over made-up data
// (devicesSettings.fixture.jsx): the owner's overview row and its badge,
// a shared-browser guest who never sees or reads them, the deep links, the
// lists polled only while their page is open, a confirmed Stop, and failures
// shown in the row they are about.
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

/** Make one request answer 502 from now on, or none when `request` is null. */
const refuse = (page, request) => page.evaluate(value => { window.__fixture.failing = value }, request)

/** The one failure showing: inside `item` and wholly on screen, where the owner just tapped. */
async function failedIn(page, item, text) {
  const alert = page.getByRole('alert')
  await alert.waitFor()
  assert.equal(await alert.count(), 1)
  assert.match(await alert.textContent(), text)
  assert.equal(await item.getByRole('alert').count(), 1, 'the failure is in its own row')
  const box = await alert.boundingBox()
  assert.ok(box.y >= 0 && box.y + box.height <= page.viewportSize().height, `on screen, not at ${box.y}`)
}

test('a failed action says so in its own row, on screen', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  const confirmed = name => page.getByRole('alertdialog').getByRole('button', { name, exact: true }).click()

  const rivera = row(page, 'Rivera’s Möbius')
  await refuse(page, 'DELETE /connect/outbound/o_1')
  await rivera.getByRole('button', { name: 'Revoke' }).click()
  await confirmed('Revoke')
  await failedIn(page, rivera, /Couldn’t confirm that access was revoked/)

  // Another row's failure joins it: a Revoke that failed never disappears unseen.
  const build = row(page, 'Build box')
  await refuse(page, 'POST /connect/outbound/o_2/reconnect')
  await build.getByRole('button', { name: 'Reconnect' }).click()
  await build.getByRole('alert').getByText(/Couldn’t confirm that Build box is reconnecting/).waitFor()
  await rivera.getByRole('alert').waitFor()

  // The next action on a row replaces what it said, and one that works clears it.
  await refuse(page, 'PATCH /connect/outbound/o_1')
  await rivera.getByRole('switch').click()
  await confirmed('Give full access')
  await rivera.getByText(/Couldn’t confirm the Full access change/).waitFor()
  assert.equal(await rivera.getByRole('alert').count(), 1)
  await refuse(page, null)
  await rivera.getByRole('button', { name: 'Revoke' }).click()
  await confirmed('Revoke')
  await rivera.getByRole('alert').waitFor({ state: 'detached' })

  // The reconnect had gone through: the row says so, and the doubt goes.
  await page.evaluate(() => {
    const { outbound } = window.__fixture
    window.__fixture.outbound = { ...outbound, connections: outbound.connections.map(item => ({ ...item, online: true, status: 'active' })) }
  })
  await build.getByRole('button', { name: 'Reconnect' }).waitFor({ state: 'detached' })
  assert.equal(await build.getByRole('alert').count(), 0)
})

test('access given by command says it is in doubt when its answer is lost', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await page.getByRole('button', { name: 'Give access' }).click()
  const form = page.locator('form')
  await form.getByRole('button', { name: 'Paste command' }).click()
  await form.getByLabel('Name', { exact: true }).fill('Kim’s Möbius')
  await form.getByLabel('Their connect command').fill('demo command')
  await refuse(page, 'POST /connect/outbound')
  await form.getByRole('button', { name: 'Give access' }).click()
  await failedIn(page, form, /Couldn’t confirm that access was given. Check the list/)
})

test("a device's failed action shows beside its button, and on its row once closed", { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  const device = page.locator('.devices-row', { hasText: 'Studio workstation' })
  const toggle = device.locator('button.settings-item')
  await refuse(page, 'POST /connect/hosts/h_0000000000000001/commands/c_build/cancel')
  await toggle.click()
  const commands = device.getByRole('button', { name: 'Commands', exact: true })
  await commands.click()
  await device.getByRole('button', { name: 'Stop', exact: true }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Stop', exact: true }).click()
  await failedIn(page, device, /Couldn’t confirm that this command was stopped/)
  await commands.click()
  await failedIn(page, device, /Couldn’t confirm that this command was stopped/)
  await toggle.click()
  await failedIn(page, device, /Couldn’t confirm that this command was stopped/)

  // The request had arrived: the command is stopping, so nothing is in doubt.
  await page.evaluate(() => {
    const [first, ...rest] = window.__fixture.hosts
    window.__fixture.hosts = [{ ...first, active_commands: first.active_commands.map(command => ({ ...command, state: 'canceling' })) }, ...rest]
  })
  await device.getByRole('alert').waitFor({ state: 'detached' })
})

test('a device added or renamed says it is in doubt when the answer is lost', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await refuse(page, 'POST /connect/hosts')
  await page.getByRole('button', { name: 'Add device' }).click()
  const form = page.locator('form')
  await form.getByRole('button', { name: 'Continue' }).click()
  await failedIn(page, form, /Couldn’t confirm that the device was added. Check the list/)
  await form.getByRole('button', { name: 'Cancel' }).click()

  const device = page.locator('.devices-row', { hasText: 'Travel laptop' })
  await refuse(page, 'PATCH /connect/hosts/h_0000000000000002')
  await device.locator('button.settings-item').click()
  await device.getByRole('button', { name: 'Rename' }).click()
  await device.getByRole('textbox').fill('Old laptop')
  await device.getByRole('button', { name: 'Save' }).click()
  await failedIn(page, device, /Couldn’t confirm the new name/)
})

test('a runner update whose answer was lost is settled by the runner itself', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await page.evaluate(() => { window.__fixture.hosts = window.__fixture.hosts.map(host => host.runner_update_available ? { ...host, online: true } : host) })
  const device = page.locator('.devices-row', { hasText: 'Lab cluster login node' })
  await refuse(page, 'POST /connect/hosts/h_0000000000000003/exec')
  await device.locator('button.settings-item').click()
  await device.getByRole('button', { name: 'Update', exact: true }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Update', exact: true }).click()
  await device.getByText(/result wasn’t reported/).waitFor()
  await page.evaluate(() => { window.__fixture.hosts = window.__fixture.hosts.map(host => ({ ...host, runner_update_available: false })) })
  await device.getByText(/Runner updated and reconnected/).waitFor()
})

test('a failed Revoke or answer on Shared Möbius shows in its own row', { skip }, async () => {
  const page = await open({ settings: 'shared-mobius' }, PHONE)
  const morgan = row(page, 'morgan-demo')
  await refuse(page, 'DELETE /connect/browser-access/g_morgan_000000000000000001')
  await morgan.getByRole('button', { name: 'Revoke' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Revoke' }).click()
  await failedIn(page, morgan, /Couldn’t confirm that access was revoked/)

  const robin = row(page, 'Robin’s Möbius')
  await refuse(page, 'POST /connect/browser-access/shared/respond')
  await robin.getByRole('button', { name: 'Accept' }).click()
  await robin.getByRole('alert').getByText('Couldn’t confirm your answer. Try again.').waitFor()

  // The answer had arrived after all: the row says so, and the doubt goes.
  await page.evaluate(() => {
    const [first, ...rest] = window.__fixture.shared
    window.__fixture.shared = [{ ...first, status: 'accepted', unread: false }, ...rest]
    window.dispatchEvent(new Event('offline'))
    window.dispatchEvent(new Event('online'))
  })
  await robin.getByRole('link', { name: 'Open' }).waitFor()
  assert.equal(await robin.getByRole('alert').count(), 0)
})

test('a lost Not now is in doubt only until the invitation shows as read', { skip }, async () => {
  const page = await open({ settings: 'shared-mobius' }, PHONE)
  const robin = row(page, 'Robin’s Möbius')
  await refuse(page, 'POST /connect/browser-access/shared/respond')
  await robin.getByRole('button', { name: 'Not now' }).click()
  await failedIn(page, robin, /Couldn’t confirm your answer/)
  await page.evaluate(() => {
    const [first, ...rest] = window.__fixture.shared
    window.__fixture.shared = [{ ...first, unread: false }, ...rest]
    window.dispatchEvent(new Event('offline'))
    window.dispatchEvent(new Event('online'))
  })
  await robin.getByRole('button', { name: 'Not now' }).waitFor({ state: 'detached' })
  await robin.getByRole('button', { name: 'Accept' }).waitFor()
  assert.equal(await robin.getByRole('alert').count(), 0)
})

test('Invite again shows its own failure over an older one, and one that works clears the row', { skip }, async () => {
  const page = await open({ settings: 'shared-mobius' }, PHONE)
  const alex = row(page, 'alex-demo')
  await refuse(page, 'DELETE /connect/browser-access/g_alex_00000000000000000002')
  await alex.getByRole('button', { name: 'Revoke' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Revoke' }).click()
  await failedIn(page, alex, /Couldn’t confirm that access was revoked/)

  await refuse(page, 'POST /connect/browser-access/accounts')
  await alex.getByRole('button', { name: 'Invite again' }).click()
  await alex.getByText(/Couldn’t confirm the invitation was added/).waitFor()
  await failedIn(page, alex, /invitation/)

  // From the form, for someone already listed, it shows once: in the form.
  await refuse(page, null)
  await page.evaluate(() => { window.__fixture.invited = window.__fixture.grants[1] })
  await alex.getByRole('button', { name: 'Invite again' }).click()
  await alex.getByRole('alert').waitFor({ state: 'detached' })
  await refuse(page, 'POST /connect/browser-access/accounts')
  await page.getByRole('button', { name: 'Invite', exact: true }).click()
  const form = page.locator('form')
  await form.getByRole('textbox').fill('alex-demo')
  await form.getByRole('button', { name: 'Invite', exact: true }).click()
  await failedIn(page, form, /Couldn’t confirm the invitation was added/)
})

test('a lost Withdraw keeps its warning once the offer is gone', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await refuse(page, 'DELETE /connect/offers/sent/s_1')
  await row(page, '@casey-demo').getByRole('button', { name: 'Withdraw' }).click()
  await failedIn(page, row(page, '@casey-demo'), /withdrawing doesn’t remove their access/)
  await page.evaluate(() => { window.__fixture.offers = { ...window.__fixture.offers, sent: [] } })
  await row(page, '@casey-demo').waitFor({ state: 'detached' })
  await page.getByRole('alert').getByText(/withdrawing doesn’t remove their access/).waitFor()
})

test('an offer whose answer was lost still explains itself once its row is gone', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  await refuse(page, 'POST /connect/offers/received/r_1/accept')
  await row(page, '@jordan-demo’s Möbius').getByRole('button', { name: 'Accept' }).click()
  await page.getByRole('alert').getByText(/Couldn’t confirm that @jordan-demo’s offer was accepted/).waitFor()
  await page.evaluate(() => { window.__fixture.offers = { ...window.__fixture.offers, received: [] } })
  await page.getByRole('heading', { name: 'Offered to you' }).waitFor({ state: 'detached' })
  await page.getByRole('alert').getByText(/Check Devices you control before answering it again/).waitFor()

  // With no row left to act on, the next action anywhere on the page clears it.
  await refuse(page, 'DELETE /connect/offers/sent/s_1')
  await row(page, '@casey-demo').getByRole('button', { name: 'Withdraw' }).click()
  await failedIn(page, row(page, '@casey-demo'), /withdrawing doesn’t remove their access/)
})

test('a pairing command that failed to load or lapsed can be asked for again', { skip }, async () => {
  const page = await open({ settings: 'devices' }, PHONE)
  const device = page.locator('.devices-row', { hasText: 'Office desktop' })
  const read = 'GET /connect/hosts/h_0000000000000004/pairing'
  await refuse(page, read)
  await device.locator('button.settings-item').click()
  await failedIn(page, device, /Couldn’t show the pairing command/)
  // Another action on the device replaces that failure, never with a guess.
  await refuse(page, 'DELETE /connect/hosts/h_0000000000000004')
  await device.getByRole('button', { name: 'Remove' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Remove' }).click()
  await failedIn(page, device, /Couldn’t confirm that this device was removed/)
  await device.getByText('Its pairing command didn’t load.').waitFor()

  await refuse(page, null)
  await page.evaluate(() => { window.__fixture.pairingSeconds = 2 })
  await device.getByRole('button', { name: 'Try again' }).click()
  await device.getByText('Run this on the device').waitFor()
  await device.getByText('Its pairing command has expired.').waitFor()
  await page.evaluate(() => { window.__fixture.pairingSeconds = 86400 })
  await device.getByRole('button', { name: 'Try again' }).click()
  await device.getByText('Run this on the device').waitFor()

  // The old command may have stopped working, so it is never shown as if it had not.
  await refuse(page, 'POST /connect/hosts/h_0000000000000004/pairing')
  await device.getByRole('button', { name: 'Make a new command' }).click()
  await failedIn(page, device, /may or may not still work/)
})
