// The location controller's code follows the shell's first paint
// (useLocationTracking.js). The real App still has to start it by itself: a
// phone that was tracking when the page reloaded keeps delivering positions,
// and one whose app was closed since is never asked to start.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from '../../components/ChatView/__tests__/mountedShellHarness.js'

const shell = await mountedShell(() => 'onDemandCards.fixture.jsx', 'the mounted location start test')
const { skip } = shell

async function openOnPhone({ trackingThisSession }) {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 } })
  await context.addInitScript(tracking => {
    window.nativeStarts = []
    window.MobiusNative = { startLocation: async options => { window.nativeStarts.push(options); return 'started' } }
    localStorage.setItem('mobius.location.enabled.v1', 'true')
    if (tracking) sessionStorage.setItem('mobius.location.session-active.v1', '1')
  }, trackingThisSession)
  const page = await context.newPage()
  const controller = page.waitForResponse(response => response.url().includes('/lib/nativeLocation.js'), { timeout: 60000 })
  await page.goto(`${shell.origin}/shell/?chat=keys`)
  await controller
  await page.waitForSelector('[data-chat-surface="painted"] .chat__list')
  return page
}

test('a reload while the phone tracks starts tracking again', { skip }, async () => {
  const page = await openOnPhone({ trackingThisSession: true })
  await page.waitForFunction(() => window.nativeStarts.length > 0)
  assert.equal(await page.evaluate(() => window.nativeStarts.length), 1)
})

test('opening the app again after it was closed does not start tracking', { skip }, async () => {
  const page = await openOnPhone({ trackingThisSession: false })
  // The controller has run: it recorded this phone as stopped.
  await page.waitForFunction(() => localStorage.getItem('mobius.location.enabled.v1') !== 'true')
  await settled(page)
  assert.equal(await page.evaluate(() => window.nativeStarts.length), 0)
})
