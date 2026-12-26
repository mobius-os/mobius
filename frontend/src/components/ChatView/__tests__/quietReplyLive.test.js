// While the agent works, a reply shows everything it does as it happens. The
// real App and scroll controller run in Chromium over an in-page fake backend
// (quietReply.fixture.jsx) that sends the reply one step at a time:
// - nothing folds, and nothing already on screen moves or goes, while it runs;
// - a dropped stream or a reload mid-run still shows everything;
// - a run waiting on the owner has not finished, so it has not folded.
// quietReplyBlock.test.js holds what happens when the run ends.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'
import { SIZES, wheel, next, snapshot, near, livePages } from './quietReplyLivePage.js'

const shell = await mountedShell(() => 'quietReply.fixture.jsx', 'the mounted live quiet-reply test')
const { skip } = shell
const open = livePages(shell)

for (const viewport of SIZES) {
  test(`while it runs, every step and message stays where it appeared (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'lead=1&upto=2')
    try {
      await wheel(page, 4000)
      let before = await snapshot(page)
      for (let step = 1; step <= 11; step += 1) {
        for (const half of [true, false]) {
          await next(page, half)
          const after = await snapshot(page)
          const what = `step ${step}${half ? ' started' : ' done'}`
          assert.equal(after.label, null, `${what}: nothing folds`)
          assert.ok(near(after.owner, before.owner), `${what}: the owner's message holds (${before.owner} -> ${after.owner})`)
          assert.ok(after.blocks.length >= before.blocks.length, `${what}: no row goes away`)
          before.blocks.forEach((block, at) => assert.ok(near(after.blocks[at].top, block.top),
            `${what}: "${block.text}" holds (${block.top} -> ${after.blocks[at].top})`))
          before = after
        }
      }
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`following a reply taller than the screen, the tail stays in view while it runs (${viewport.width}px)`, { skip }, async () => {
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
}

test('a dropped stream replays the run and a reload joins it mid-way: everything still shows', { skip }, async () => {
  const { page, errors } = await open(SIZES[1], 'upto=8')
  try {
    const before = await snapshot(page)
    // Not even for a moment: a block that came and went would throw the reader.
    await page.evaluate(() => {
      window.sawBlock = false
      new MutationObserver(() => { window.sawBlock ||= !!document.querySelector('.chat__reply-fold') })
        .observe(document.body, { subtree: true, childList: true })
    })
    const opens = await page.evaluate(() => window.streamOpens)
    await page.evaluate(() => window.drop())
    await page.waitForFunction(count => window.streamOpens > count, opens, { timeout: 30000 })
    await page.waitForTimeout(300)
    await settled(page)
    const replayed = await snapshot(page)
    assert.equal(replayed.label, null)
    assert.equal(await page.evaluate(() => window.sawBlock), false, 'nothing folds while the stream is away')
    assert.deepEqual(replayed.blocks.map(block => block.text), before.blocks.map(block => block.text))
    // The address the shell shows may drop the fixture's query: load it again.
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=live&upto=8`)
    await page.waitForSelector('.chat__list .chat__reply:visible', { timeout: 60000 })
    await settled(page)
    const reloaded = await snapshot(page)
    assert.equal(reloaded.label, null)
    assert.deepEqual(reloaded.blocks.map(block => block.text), before.blocks.map(block => block.text))
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('a run waiting on the owner has not finished: its work and the question both show', { skip }, async () => {
  const { page, errors } = await open(SIZES[1], 'ask=1')
  try {
    await page.getByText('Keep the switch in the header, or move it to Settings?').first().waitFor({ timeout: 30000 })
    const now = await snapshot(page)
    assert.equal(now.label, null)
    assert.ok(now.blocks.some(block => block.text.startsWith('The app already uses')), JSON.stringify(now.blocks))
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})
