// While the agent works, its one line (foldFinishedReply, live) collects each
// finished step and counts up; the current step streams below it. The real
// App and scroll controller run in Chromium over an in-page fake backend
// (quietReply.fixture.jsx) that sends the reply one step at a time. This suite:
// a step moves into the line only once the next step or text has started, in
// place, so nothing the reader sees moves (following the tail, following a reply
// taller than the screen, or scrolled up). quietReplyLiveLine.test.js holds the
// rest (helpers in quietReplyLivePage.js).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './mountedShellHarness.js'
import { SIZES, wheel, next, snapshot, near, livePages } from './quietReplyLivePage.js'

const shell = await mountedShell(() => 'quietReply.fixture.jsx', 'the mounted live quiet-reply test')
const { skip } = shell
const open = livePages(shell)

for (const viewport of SIZES) {
  test(`each finished step moves into the line in place; the running step stays below it (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'lead=1&upto=2')
    try {
      await wheel(page, 4000)
      let before = await snapshot(page)
      assert.equal(before.label, null, 'no line while the first step is still running')
      for (let step = 1; step <= 11; step += 1) {
        for (const half of [true, false]) {
          await next(page, half)
          const after = await snapshot(page)
          const what = `step ${step}${half ? ' started' : ' done'}`
          assert.ok(near(after.owner, before.owner), `${what}: the owner's message holds (${before.owner} -> ${after.owner})`)
          const tail = after.blocks.at(-1)
          assert.equal(tail.line, false, `${what}: the current step is never inside the line`)
          if (half && step !== 5) assert.match(tail.text, /…|Thinking|Viewing/, `${what}: the running step shows (${tail.text})`)
          for (const block of before.blocks) {
            const still = after.blocks.find(other => other.text === block.text && !block.line)
            if (still) assert.ok(near(still.top, block.top), `${what}: "${block.text}" holds (${block.top} -> ${still.top})`)
          }
          const lineBefore = before.blocks.find(block => block.line)
          const lineAfter = after.blocks.find(block => block.line)
          if (lineBefore) assert.ok(lineAfter && near(lineAfter.top, lineBefore.top), `${what}: the line holds`)
          // The step that moved in leaves its place to the one now running.
          const gone = before.blocks.at(-1)
          if (!gone.line && !after.blocks.some(block => block.text === gone.text)) {
            // (The first one to move in leaves its place to the line itself.)
            const taker = lineBefore ? tail : lineAfter
            assert.ok(near(taker.top, gone.top), `${what}: the finished step's place is taken, not closed up (${gone.top} -> ${taker.top})`)
          }
          before = after
        }
      }
      assert.match(before.label, /^Working for 2 min · 9 steps$/)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`following a reply taller than the screen, the tail stays in view as steps move in (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'long=1&upto=12')
    try {
      await wheel(page, 4000)
      for (let step = 0; step < 12; step += 1) {
        await next(page)
        const now = await snapshot(page)
        assert.equal(now.mode, 'FOLLOW_BOTTOM', `step ${step}: the reader still follows`)
        const tail = now.blocks.at(-1)
        assert.ok(tail.top > 0 && tail.top < now.height - 20, `step ${step}: the newest step is in view (${tail.top})`)
      }
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`scrolled up, an earlier message holds while steps move in (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'long=1&upto=12')
    try {
      await wheel(page, 4000)
      await wheel(page, -viewport.height * 2)
      const before = await snapshot(page)
      assert.ok(before.tidy != null && before.tidy > -200 && before.tidy < viewport.height, `the earlier message is in view (${before.tidy})`)
      for (let step = 0; step < 6; step += 1) await next(page)
      const after = await snapshot(page)
      assert.ok(near(after.tidy, before.tidy), `the message the reader was reading holds (${before.tidy} -> ${after.tidy})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}