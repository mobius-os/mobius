// A message sent in Builder is still at the top when the owner returns to
// Standard: the real App runs in Chromium over an in-page fake backend
// (builderSwitchPin.fixture.jsx). Standard already shows the chat, so its copy
// stays mounted, hidden, with the rows it had; Builder holds two tabs, so the
// reading position is handed over by the copy that leaves (not the one-chat
// handoff). Returning, Standard must restore that place against the rows the
// Builder copy saved it with, not its own older rows, where the sent message
// does not exist yet and the place fell back to the old tail.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import * as paneModel from '../../Shell/paneModel.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'the mounted Builder switch pin test')
const { skip } = shell

const PIN = 4
const SIZES = [['phone', { width: 412, height: 860 }, true], ['desktop', { width: 1280, height: 900 }, false]]
const surface = world => `[data-chat-surface="painted"][data-chat-world="${world}"][data-chat-id="pin"]`

// Standard shows `pin`; the Builder tree behind it holds `other` and `pin`,
// with `pin` selected.
const workspace = paneModel.serializeWorkspace(paneModel.setSingleScreen(paneModel.seedFromFlatTabs([
  { kind: 'chat', id: 'other' }, { kind: 'chat', id: 'pin' },
]), { kind: 'chat', id: 'pin' }))

async function open(viewport, mobile) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  await context.addInitScript(([key, value]) => localStorage.setItem(key, value), [paneModel.STORAGE_KEY, workspace])
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${shell.origin}/shell/`)
  await page.waitForSelector(`${surface('standard')} [data-key="a7"]`, { timeout: 60000 })
  await settled(page)
  return { context, page }
}

// Shift+Enter on the logo flips the world, as the keyboard path does.
async function flip(page, world) {
  await page.getByRole('button', { name: 'Toggle navigation', exact: true }).focus()
  await page.keyboard.press('Shift+Enter')
  await page.waitForSelector(surface(world), { timeout: 10000 })
  await settled(page)
}

// The owner reads to the end of the conversation, then sends: a send pins only
// from the physical tail (R2), and a chat opens at its latest turn instead.
async function send(page, world, text) {
  const painted = page.locator(surface(world))
  await painted.locator('.chat__editor-content').fill(text)
  await painted.locator('.chat__scroll').evaluate(scroller => {
    scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 2000, bubbles: true }))
    scroller.scrollTop = scroller.scrollHeight
  })
  await settled(page)
  await painted.locator('.chat__send').click()
  await painted.locator('.chat__msg--user').filter({ hasText: text }).waitFor()
  await page.waitForFunction(() => window.turn.running)
  await settled(page)
}

// Where the latest message sits, from the top of the transcript's visible area.
const measure = (page, world) => page.locator(`${surface(world)} .chat__scroll`).evaluate(scroller => {
  const last = [...scroller.querySelectorAll('.chat__msg--user')].at(-1)
  return {
    text: last.textContent.trim(),
    mode: scroller.dataset.scrollMode,
    pin: Math.round(last.offsetTop - scroller.scrollTop),
  }
})

for (const [device, viewport, mobile] of SIZES) {
  for (const ended of [false, true]) {
    test(`${device}: a Builder send ${ended ? 'that finished' : 'still replying'} is still at the top back in Standard`, { skip }, async () => {
      const { context, page } = await open(viewport, mobile)
      try {
        await flip(page, 'builder')
        await send(page, 'builder', 'Where should the new bed go?')
        const builder = await measure(page, 'builder')
        assert.ok(Math.abs(builder.pin - PIN) <= 1, `pinned in Builder: ${JSON.stringify(builder)}`)

        if (ended) {
          await page.evaluate(() => window.turn.end())
          await page.locator(`${surface('builder')} .chat__stop`).waitFor({ state: 'hidden' })
          await settled(page)
        }
        await flip(page, 'standard')
        const standard = await measure(page, 'standard')
        assert.ok(standard.text.startsWith('Where should the new bed go?'), `Standard shows the message sent in Builder: ${JSON.stringify(standard)}`)
        // At its pin, not left a screen below at the old tail. Leaving
        // Builder's pushed layout can still offset it by up to one tab row
        // (STRIP_H at most); that is separate from this restore.
        assert.ok(standard.pin >= PIN - 1 && standard.pin <= PIN + paneModel.STRIP_H + 1, `at the top in Standard: ${JSON.stringify(standard)}`)

        if (!ended) {
          await page.evaluate(() => window.turn.end())
          await page.locator(`${surface('standard')} .chat__stop`).waitFor({ state: 'hidden' })
          await settled(page)
          // Builder's copy left while the reply was live; back there, the
          // finished reply is drawn once, not beside the live text it held.
          await flip(page, 'builder')
          const replies = page.locator(`${surface('builder')} .chat__msg--assistant`).filter({ hasText: 'Reply 1:' })
          assert.equal(await replies.count(), 1, 'the finished reply is drawn once in Builder')
        }
      } finally { await context.close() }
    })
  }
}
