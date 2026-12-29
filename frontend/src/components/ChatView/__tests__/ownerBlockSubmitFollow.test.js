// Submitting the block moves nothing (see ownerBlockSubmit.test.js): the real App
// runs in Chromium over an in-page fake backend (ownerBlockSubmit.fixture.jsx), the
// chat sits at its bottom with the block just above the asking reply's footer,
// and the block's top is read every frame from the press until the turn's
// first text, at phone and desktop sizes, with every entry answered and with only
// one. The started turn's own reads answer 300ms late, so the time between the
// answer's response and the Thinking row spans many frames.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'
import { SIZES, submitPages, foldFrame, stillFrom, describeFrames } from './ownerBlockSubmitPage.js'

const shell = await mountedShell(() => 'ownerBlockSubmit.fixture.jsx', 'the mounted block-submit follow test')
const { skip } = shell
const openAndAnswer = submitPages(shell)

// The turn's first rows before its text: a fast start opens with Thinking,
// then a streamed thought and a running command; a slow one (its reads 1.5s
// late) with a compaction notice, then a thought.
const STARTS = [
  ['fast start', 'start=0&script=thinking@300,tool@1300,text@2300'],
  ['slow start', 'start=1500&script=compact@300,text@1300'],
]

for (const [device, viewport, mobile] of SIZES) {
  for (const answered of ['every entry', 'one entry']) {
    for (const [start, query] of STARTS) {
      test(`Following the bottom, the block does not move from Submit (or its fold) until the turn's first text (${device}, ${answered} answered, ${start})`, { skip }, async () => {
        const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
        try {
          const page = await context.newPage()
          await openAndAnswer(page, `delay=150&${query}`, { every: answered === 'every entry', follow: true })
          await page.evaluate(() => window.blockFrames.start())
          await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
          await page.waitForSelector(':is(.owner-requests-row, .owner-requests-record) ~ .chat__reply .chat__text', { timeout: 15000 })
          if (answered === 'one entry' && start === 'fast start') await shot(page, `partial-text-${device}.png`)
          await settled(page)
          const frames = await page.evaluate(() => window.blockFrames.stop())

          const textAt = frames.findIndex(frame => frame.text)
          const thinkingAt = frames.findIndex(frame => frame.thinking)
          assert.ok(thinkingAt > 0 && textAt > thinkingAt, `Thinking, then text: ${describeFrames(frames)}`)
          assert.ok(frames.slice(thinkingAt, textAt).some(frame => !frame.thinking && !frame.footer),
            'the turn’s first activity replaced its Thinking row before the text')
          // A partial answer shrinks the block once, in the Submit frame.
          const from = answered === 'every entry' ? 0 : foldFrame(frames)
          assert.ok(from >= 0 && from < thinkingAt, describeFrames(frames))
          stillFrom(frames, 'top', 0, Math.max(from, 1))
          stillFrom(frames, 'top', from, textAt)
          if (answered === 'one entry') {
            assert.ok(frames[from].toneMark, 'the trace line is drawn in the fold frame')
            assert.ok(frames.slice(from, textAt).every(frame => !frame.toneVisible && frame.toneMark), 'the fold holds, with its trace')
          }
          assert.ok(frames.slice(0, thinkingAt).every(frame => frame.footer),
            'the footer’s line is held until the Thinking row takes its place in the same frame')
          assert.equal(frames.at(-1).mode, 'FOLLOW_BOTTOM', `the reader follows the bottom throughout: ${frames.map(frame => `${frame.mode}/${frame.scrollTop}/${frame.bottomGap}/${frame.scrollHeight}`).join(' ')}`)
          assert.ok(frames.at(-1).text, 'the continuing reply is visible after the protected interval')
        } finally {
          await context.close()
        }
      })
    }
  }
}

test('A first line taller than the slot grows downward by exactly its excess (phone)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[0][1], deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'delay=150&start=0&script=longtool@300', { every: true, follow: true })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForSelector('.chat__reply--opening', { timeout: 15000 })
    await settled(page)
    const frames = await page.evaluate(() => window.blockFrames.stop())
    const { slot, row } = await page.evaluate(() => {
      // Every entry answered: the record stands where the block was.
      const opening = document.querySelector(':is(.owner-requests-row, .owner-requests-record) + .chat__reply--opening')
      return { slot: parseFloat(getComputedStyle(opening).minHeight), row: opening.getBoundingClientRect().height }
    })
    assert.ok(row > slot, `the wrapped command line (${row}px) is taller than the slot (${slot}px)`)
    const tops = [...new Set(frames.map(frame => frame.top))]
    assert.deepEqual(tops, [frames[0].top, frames[0].top - Math.round(row - slot)],
      `the block stays, then moves up once by the line's excess as the view follows: ${describeFrames(frames)}`)
  } finally {
    await context.close()
  }
})
