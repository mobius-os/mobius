// The Auto-continue switch on a paused chat's card downloads when a chat shows
// it, not with the app. In Chromium (autoContinueSwitch.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('autoContinueSwitch.fixture.jsx')

const SWITCH_CODE = /components[_/]Switch/

async function turnsOff(page) {
  const control = page.getByRole('switch', { name: 'Auto-continue' })
  await control.waitFor()
  assert.equal(await control.isChecked(), true)
  await page.getByText('Auto-continue').click()
  assert.equal(await control.isChecked(), false, 'a tap on the label turns it off')
}

test('the row keeps its shape when the switch arrives, and the switch works', { skip }, async () => {
  const page = await open({}, { viewport: { width: 390, height: 844 } })
  let release
  const released = new Promise(done => { release = done })
  await page.route(SWITCH_CODE, async route => { await released; await route.continue() })
  await page.evaluate(() => window.show())
  const label = page.getByText('Auto-continue')
  await label.waitFor()
  assert.equal(await page.getByRole('switch').count(), 0, 'its code is still on the way')
  const before = [await label.boundingBox(), await page.locator('.chat__retry-next').boundingBox()]
  release()
  await turnsOff(page)
  assert.deepEqual([await label.boundingBox(), await page.locator('.chat__retry-next').boundingBox()], before)
})

test('a switch whose code fails to download is the browser’s own', { skip }, async () => {
  const page = await open()
  await page.route(SWITCH_CODE, route => route.abort())
  await page.evaluate(() => window.show())
  await turnsOff(page)
})
