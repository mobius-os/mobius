// The line of a finished wait ("Wait completed") has one place: it leads the
// reply that takes the result, from that reply's first frame, and never moves
// what is being read; until then the wait is owed above the message box.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'the line of a finished wait')

/** Each distinct frame: which reply shows the line and where in it, whether
 * the wait is above the message box, and the largest move of the prose read. */
const watch = page => page.evaluate(() => {
  const seen = window.lines = { frames: [], moved: 0 }
  let top = null
  const read = () => {
    requestAnimationFrame(read)
    const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility())
    const lines = [...scroller.querySelectorAll('.chat__wait-history')].map(line => {
      const reply = line.closest('[data-key]')
      const prose = [...reply.querySelectorAll('.chat__text')].find(node => node.textContent.trim())
      const leads = prose && (line.compareDocumentPosition(prose) & Node.DOCUMENT_POSITION_FOLLOWING)
      return prose ? `${leads ? 'leads' : 'closes'} "${prose.textContent.slice(0, 12)}"` : 'alone'
    })
    const owed = [...document.querySelectorAll('.chat__waits .chat__wait-card')].length
    const frame = `${lines.join(' + ') || 'none'} / owed ${owed}`
    if (seen.frames.at(-1) !== frame) seen.frames.push(frame)
    const prose = [...scroller.querySelectorAll('.chat__text')].find(node => node.textContent.startsWith('The checks'))
    const now = prose ? prose.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop : null
    if (top != null && now != null) seen.moved = Math.max(seen.moved, Math.abs(Math.round(now - top)))
    top = now
  }
  read()
})

for (const slow of [0, 600]) {
  test(`a wait that wakes the chat leads its reply from the start (reads take ${slow} ms)`, { skip: shell.skip, timeout: 90000 }, async () => {
    const context = await shell.browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 1 })
    try {
      const page = await context.newPage()
      await page.goto(`${shell.origin}/shell/?chat=restart&items=1`)
      await page.waitForSelector('[data-request-id]', { timeout: 60000 })
      await settled(page)
      await page.evaluate(() => window.turn.arm('ci'))
      await page.waitForSelector('.chat__waits .chat__wait-card')
      await page.evaluate(ms => { window.server.readDelay = ms }, slow)
      await watch(page)
      await page.evaluate(() => window.turn.fire())
      await page.waitForFunction(() => window.server.state.running && window.turn.attached())
      // The turn takes its results, then an agent needs a moment for its first words.
      await page.waitForTimeout(700 + slow)
      await page.evaluate(() => window.turn.text('The checks passed, so I am merging it. '))
      await page.waitForTimeout(400)
      await page.evaluate(() => window.turn.end())
      await page.waitForTimeout(1200 + 2 * slow)
      const { frames, moved } = await page.evaluate(() => window.lines)
      assert.deepEqual(frames.filter(frame => /closes|\+/.test(frame)), [], frames.join(' | '))
      const first = frames.findIndex(frame => frame.startsWith('leads'))
      assert.ok(first > 0 && frames.slice(first).every(frame => frame.startsWith('leads "The')), frames.join(' | '))
      assert.equal(frames.some(frame => frame.startsWith('leads') && frame.endsWith('owed 1')), false, 'never in both places')
      assert.ok(moved <= 2, `the reply moved ${moved}px: ${frames.join(' | ')}`)
    } finally {
      await context.close()
    }
  })
}
