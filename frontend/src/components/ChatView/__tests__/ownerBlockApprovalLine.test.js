// An approval is announced by its card alone: no "Asked for approval" line is
// drawn beside it (it would say the same thing twice). Watched on every frame through the
// order that made one come and go: a Submit just as a turn the owner did not
// start (a helper's result) begins, so the server queues the answer.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'the approval with no line beside it')

const watch = page => page.evaluate(() => {
  const seen = window.lineWatch = { faults: [], frames: 0, step: 'the open card' }
  const read = () => {
    if (window.lineWatch !== seen) return
    requestAnimationFrame(read)
    const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
    if (!scroller?.querySelector('[data-key]')) return
    seen.frames += 1
    if (document.querySelector('.owner-requests-row--aside')) seen.faults.push(seen.step)
  }
  read()
})

for (const [device, viewport, mobile] of [['desktop', { width: 1440, height: 900 }, false], ['phone', { width: 390, height: 844 }, true]]) {
  test(`an approval answered while another turn starts never has a line above it (${device})`, { skip: shell.skip, timeout: 60000 }, async () => {
    const context = await shell.browser.newContext({ viewport, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await page.goto(`${shell.origin}/shell/?chat=restart&approval=1`)
      await page.waitForSelector('[data-request-id="r-publish"]')
      await settled(page)
      await page.locator('.owner-requests [data-request-id="r-publish"] [role="radio"]').first().click()
      // Reads are slow, so the empty reply reaches the view well after the
      // answer's record does.
      await page.evaluate(() => { window.server.readDelay = 600 })
      await watch(page)
      await page.evaluate(() => {
        window.lineWatch.step = 'Submit'
        window.turn.start('helper-result')
        document.querySelector('.owner-requests .qcard__submit').click()
      })
      await page.waitForFunction(() => window.server.state.queued.length === 1)
      await page.waitForTimeout(400)
      await page.evaluate(() => { window.lineWatch.step = 'the other turn ends with nothing written'; window.turn.end() })
      await page.waitForFunction(() => window.server.state.runId === 'a-answer')
      await page.waitForTimeout(1500)
      await page.evaluate(() => { window.lineWatch.step = 'the answer’s own turn'; window.turn.text('Publishing now. ') })
      await page.waitForTimeout(400)
      await page.evaluate(() => { window.lineWatch.step = 'its end'; window.turn.end() })
      await page.waitForTimeout(1500)
      const { faults, frames } = await page.evaluate(() => window.lineWatch)
      assert.ok(frames > 60, `watched on ${frames} frames`)
      assert.deepEqual([...new Set(faults)], [], 'the steps a line was drawn in')
    } finally {
      await context.close()
    }
  })
}
