// Mounted shell contract for open owner requests across running and finished replies:
// Stop and the stopped run's close.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import { SIZES, quietPages, watchBlock, assertBlockSteppedAside } from './ownerBlockQuietPage.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted quiet-turn Stop test')
const { skip } = shell
const withPage = quietPages(shell)

// Stop answers once the runner is gone, but the run row closes only when the
// runner's teardown does; until then the chat detail still reads the turn as
// running. The block comes back once, below the stopped reply.
for (const [device, viewport, mobile] of SIZES) {
  test(`through Stop and the stopped run's close the block comes back once, below the stopped reply (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await watchBlock(page)
      await page.evaluate(() => { window.turn.start('run-stopped'); window.turn.text('Checking every link in the notes. ') })
      await page.waitForFunction(() => document.body.textContent.includes('Checking every link'))
      await page.evaluate(() => {
        window.stopFollows = []
        const tick = () => {
          if (!window.stopFollows) return
          let before = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')?.previousElementSibling
          while (before && !before.querySelector('.chat__text')) before = before.previousElementSibling
          const follows = before?.querySelector('.chat__text')?.textContent.slice(0, 19)
          if (follows && window.stopFollows.at(-1) !== follows) window.stopFollows.push(follows)
          requestAnimationFrame(tick)
        }
        requestAnimationFrame(tick)
      })
      await page.getByRole('button', { name: 'Stop' }).click()
      await page.waitForFunction(() => window.stopCalls > 0)
      // The runner's teardown takes a while to close the run.
      await page.waitForTimeout(1200)
      await page.evaluate(() => window.turn.stopped())
      await page.waitForFunction(() => !document.querySelector('.chat__stop'), null, { timeout: 10000 })
      await settled(page)
      assert.deepEqual(await page.evaluate(() => { const list = window.stopFollows; window.stopFollows = null; return list }), ['Checking every link'])
      await assertBlockSteppedAside(page)
    })
  })
}

// After a press on the block the whole chat (transcript and composer) could
// sit 32px to the left, its left edge cut off. The scroller is 32px
// wider than the chat to keep its scrollbar out of view, and the chat clipped
// it with `overflow: hidden`, which still scrolls by script: an element
// scrolled into view centred (the test browser's click retry did it here,
// for a Submit under the composer) scrolled the chat sideways, and nothing
// scrolled it back.
test('the chat never scrolls sideways, even when something in it is scrolled into view centred (phone)', { skip }, async () => {
  await withPage({ width: 412, height: 915 }, true, '', async page => {
    const lefts = () => page.evaluate(() => ({
      chat: [...document.querySelectorAll('.chat')].map(node => node.scrollLeft),
      composer: Math.round([...document.querySelectorAll('.chat__foot')].find(node => node.checkVisibility()).getBoundingClientRect().left),
    }))
    const before = await lefts()
    await page.evaluate(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) .qcard__submit')
      .scrollIntoView({ block: 'center', inline: 'center' }))
    await settled(page)
    const after = await lefts()
    assert.ok(after.chat.every(left => left === 0), `no chat scrolled sideways: ${JSON.stringify({ before, after })}`)
    assert.equal(after.composer, before.composer, 'the message box keeps its left edge')
  })
})

// Every frame from the press: whether Stop is drawn, as changes only.
const watchStop = page => page.evaluate(() => {
  window.stopShown = []
  const tick = () => {
    if (!window.stopShown) return
    const shown = !!document.querySelector('.chat__stop')
    if (window.stopShown.at(-1) !== shown) window.stopShown.push(shown)
    requestAnimationFrame(tick)
  }
  tick()
})
const stopFrames = page => page.evaluate(() => { const list = window.stopShown; window.stopShown = null; return list })
const followsPartial = page => page.waitForFunction(() => {
  const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
    .find(node => node.checkVisibility({ checkVisibilityCSS: true }) && node.querySelector('[data-request-id]'))
  let before = row?.previousElementSibling
  while (before && !before.querySelector('.chat__text')) before = before.previousElementSibling
  return before?.textContent.includes('Checking every link')
}, null, { timeout: 10000 })
const SAVED_TAIL = 'The close saved this last sentence.'

// A teardown slower than Stop's confirmation reads must not leave
// the turn stuck as running. Past those reads the stop counts as done (the
// server already said the run ended). The
// close's own end signal then brings the saved reply, with or without a Goal
// (a Goal's stream end reads the detail too, and must not bring Stop back).
for (const [label, query] of [['', ''], [' in a Goal chat', '&goal=1']]) {
  test(`a run that closes after Stop has stopped reading still ends the turn, and its saved reply comes${label} (desktop)`, { skip }, async () => {
    await withPage(SIZES[1][1], false, query, async page => {
      await page.evaluate(() => { window.turn.start('run-slow'); window.turn.text('Checking every link in the notes. ') })
      await page.waitForFunction(() => document.body.textContent.includes('Checking every link'))
      const stop = page.getByRole('button', { name: 'Stop' })
      await stop.waitFor()
      await watchStop(page)
      await stop.click()
      await page.waitForFunction(() => window.stopCalls > 0)
      // Stop has made every confirmation read (STOP_CLOSE_READS_MS) and the
      // run is still closing: the stop counts as done, the turn is not running.
      await page.waitForFunction(() => !document.querySelector('.chat__stop'), null, { timeout: 20000 })
      await page.evaluate(tail => window.turn.stopped(`Checking every link in the notes. ${tail}`), SAVED_TAIL)
      await followsPartial(page)
      await page.waitForFunction(tail => document.body.textContent.includes(tail), SAVED_TAIL, { timeout: 10000 })
      assert.deepEqual(await stopFrames(page), [true, false], 'Stop, once gone, never returns while the stopped run closes')
    })
  })
}

// The run closes after Stop's last confirmation read was answered "runner
// gone, run still open", but before that answer reaches Stop: both end signals
// arrive meanwhile, and the answer is older than the close. Stop must not
// settle on it: once it lets go, the run is read afresh and the saved reply comes.
test('a run that closes while Stop\'s last confirmation answer is in flight still brings its saved reply (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.evaluate(() => { window.turn.start('run-late'); window.turn.text('Checking every link in the notes. ') })
    await page.waitForFunction(() => document.body.textContent.includes('Checking every link'))
    const stop = page.getByRole('button', { name: 'Stop' })
    await stop.waitFor()
    await watchStop(page)
    await page.evaluate(() => { window.holdFinalStopRead = true })
    await stop.click()
    await page.waitForFunction(() => window.finalStopReadHeld, null, { timeout: 20000 })
    await page.evaluate(tail => window.turn.stopped(`Checking every link in the notes. ${tail}`), SAVED_TAIL)
    await page.evaluate(() => window.releaseFinalStopRead())
    await page.waitForFunction(tail => document.body.textContent.includes(tail), SAVED_TAIL, { timeout: 10000 })
    await followsPartial(page)
    assert.deepEqual(await stopFrames(page), [true, false], 'Stop, once gone, never returns')
  })
})

// The run closes while Stop is still confirming, so both end signals arrive
// in that window. Stop reads only the runtime for them; the saved reply, which
// differs from what streamed, is then read once the stop is confirmed.
test('a run that closes while Stop is confirming still brings its saved reply (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.evaluate(() => { window.turn.start('run-fast'); window.turn.text('Checking every link in the notes. ') })
    await page.waitForFunction(() => document.body.textContent.includes('Checking every link'))
    const stop = page.getByRole('button', { name: 'Stop' })
    await stop.waitFor()
    await watchStop(page)
    await stop.click()
    await page.waitForFunction(() => window.stopCalls > 0)
    await page.evaluate(tail => window.turn.stopped(`Checking every link in the notes. ${tail}`), SAVED_TAIL)
    await page.waitForFunction(tail => document.body.textContent.includes(tail), SAVED_TAIL, { timeout: 10000 })
    await followsPartial(page)
    assert.deepEqual(await stopFrames(page), [true, false], 'Stop, once gone, never returns')
  })
})
