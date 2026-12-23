// The first message of a new chat can outlive a connection outage: it is kept on
// the device and sent later. That chat is then used, so the next New chat must
// open a fresh one and never show the earlier conversation on the way. The real
// App runs in Chromium over an in-page fake backend (builderSwitchPin.fixture.jsx).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from '../../ChatView/__tests__/ownerMountHarness.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'the mounted new chat test')
const { skip } = shell

const painted = '[data-chat-surface="painted"]'
const EARLIER = 'What grows in shade?'

async function fromDrawer(page, item) {
  await page.getByRole('button', { name: 'Toggle navigation', exact: true }).tap()
  await page.locator('.drawer--open').waitFor()
  await settled(page)
  await page.locator('.drawer').getByText(item, { exact: true }).first().tap()
}

test('New chat never shows the chat whose first message waited out an outage', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${painted}[data-chat-id="pin"] [data-key="a7"]`, { timeout: 60000 })
    await settled(page)

    await fromDrawer(page, 'New chat')
    const blank = page.locator(`${painted}:not([data-chat-id="pin"])`)
    await blank.locator('.chat__editor-content').waitFor()
    await settled(page)
    const earlier = await blank.getAttribute('data-chat-id')
    await page.evaluate(() => window.outage(true))
    await blank.locator('.chat__editor-content').fill(EARLIER)
    await blank.locator('.chat__send').tap()
    await blank.locator('.queued').filter({ hasText: EARLIER }).waitFor()
    await page.evaluate(() => window.outage(false))
    await page.waitForFunction(() => window.turn.running, null, { timeout: 30000 })
    await page.evaluate(() => window.turn.end())
    await settled(page)

    await fromDrawer(page, 'Garden plan')
    await page.waitForSelector(`${painted}[data-chat-id="pin"]`)
    await settled(page)
    // Every chat painted from the tap until the new one has settled.
    await page.evaluate(selector => {
      window.seen = new Set()
      const tick = () => {
        for (const node of document.querySelectorAll(selector)) window.seen.add(node.dataset.chatId)
        requestAnimationFrame(tick)
      }
      requestAnimationFrame(tick)
    }, painted)
    await fromDrawer(page, 'New chat')
    await page.waitForFunction(([selector, old]) => {
      const id = document.querySelector(selector)?.dataset.chatId
      return id && id !== 'pin' && id !== old
    }, [painted, earlier])
    await settled(page)
    const seen = await page.evaluate(() => [...window.seen])
    assert.ok(!seen.includes(earlier), `painted ${seen.join(', ')}; the earlier chat is ${earlier}`)
  } finally { await context.close() }
})
