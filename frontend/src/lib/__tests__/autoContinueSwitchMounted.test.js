// The Auto-continue switch on a paused chat's card downloads when a chat shows
// it, not with the app. In Chromium (autoContinueSwitch.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('autoContinueSwitch.fixture.jsx')

const SWITCH_CODE = /components[_/]Switch/

// Shows the card, once its switch has asked for its code: the route must have
// matched, or the code was never held or refused.
async function show(page) {
  const asked = page.waitForRequest(SWITCH_CODE)
  await page.evaluate(() => window.show())
  await asked
}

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
  await show(page)
  const label = page.getByText('Auto-continue')
  await label.waitFor()
  assert.equal(await page.getByRole('switch').count(), 0, 'its code is still on the way')
  const before = [await label.boundingBox(), await page.locator('.chat__limit-options').boundingBox()]
  release()
  await turnsOff(page)
  assert.deepEqual([await label.boundingBox(), await page.locator('.chat__limit-options').boundingBox()], before)
})

test('a switch whose code fails to download is the browser’s own', { skip }, async () => {
  const page = await open()
  await page.route(SWITCH_CODE, route => route.abort())
  await show(page)
  await turnsOff(page)
})

test('Technical details and the switch never cover each other, however little room there is', { skip }, async () => {
  for (const { width, text } of [{ width: 390, text: 12 }, { width: 320, text: 12 }, { width: 280, text: 12 }, { width: 390, text: 20 }]) {
    const page = await open({}, { viewport: { width, height: 844 }, hasTouch: true })
    await page.addStyleTag({ content: `.chat__limit-options :is(summary, label) { font-size: ${text}px; }` })
    await page.evaluate(() => window.show())
    await page.getByRole('switch').waitFor()
    const measure = () => page.evaluate(() => {
      const box = selector => document.querySelector(selector).getBoundingClientRect()
      const reaches = selector => {
        const { left, right, top, bottom } = box(selector)
        const target = document.querySelector(selector)
        return [left + 1, (left + right) / 2, right - 1].every(x => [top + 1, bottom - 1].every(y => target.contains(document.elementFromPoint(x, y))))
      }
      const row = box('.chat__limit-options')
      return {
        summary: reaches('.chat__limit-options summary'), policy: reaches('.chat__auto-continue'),
        retry: box('.chat__recovery-action').top - row.bottom,
        top: box('.chat__auto-continue').top, rowTop: row.top, rowWidth: row.width, rowEnd: row.right,
        end: box('.chat__auto-continue').right, details: box('.chat__recovery-details > :not(summary)').width,
      }
    })
    const at = `${width}px, ${text}px text`
    const closed = await measure()
    assert.ok(closed.summary && closed.policy, `${at}: a tap anywhere on either control reaches it`)
    assert.ok(closed.retry >= 5, `${at}: the buttons' tap area stays clear of the row (${closed.retry})`)
    assert.ok(Math.abs(closed.end - closed.rowEnd) < 1, `${at}: the switch ends the row`)
    if (width === 390 && text === 12) assert.equal(closed.top, closed.rowTop, 'both share one row on an ordinary phone')
    await page.locator('summary').click()
    const opened = await measure()
    assert.ok(opened.summary && opened.policy, `${at}: both stay reachable with the details open`)
    assert.ok(Math.abs(opened.details - opened.rowWidth) < 1, `${at}: opened details use the full width`)
    if (width === 390 && text === 12) assert.equal(opened.top, closed.top, 'opening the details never moves the switch')
    await page.context().close()
  }
})
