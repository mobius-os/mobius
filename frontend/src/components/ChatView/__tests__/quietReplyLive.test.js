// While the agent works, a reply shows everything it does as it happens. The
// real App and scroll controller run in Chromium over an in-page fake backend
// (quietReply.fixture.jsx) that sends the reply one step at a time:
// - nothing folds, and nothing already on screen moves or goes, while it runs;
// - a dropped stream or a reload mid-run still shows everything;
// - a message the owner sends mid-run folds nothing above it;
// - a run waiting on the owner has not finished, so it has not folded.
// quietReplyBlock.test.js holds what happens when the run ends.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'
import { SIZES, wheel, next, snapshot, near, ended, livePages } from './quietReplyLivePage.js'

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

for (const viewport of SIZES) {
  test(`a message sent mid-run leaves the work above it on screen until the run ends (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'cut=6&upto=9')
    const above = page.locator('.chat__reply:visible', { hasText: 'mostly wiring' })
    const folds = page.locator('.chat__reply-fold:visible')
    try {
      await wheel(page, 4000)
      const message = page.locator('.chat__msg--user:visible', { hasText: 'Keep the switch small' })
      assert.equal(await folds.count(), 0, 'nothing folds while the run goes on')
      assert.equal(await above.getByText('Searched Memory').first().isVisible(), true)
      await page.evaluate(() => window.answer())
      await page.getByText('remembers your choice').first().waitFor({ timeout: 30000 })
      await settled(page)
      assert.equal(await folds.count(), 0)
      const top = async () => (await message.boundingBox()).y
      const before = await top()
      await page.evaluate(() => window.finish())
      await ended(page)
      await settled(page)
      assert.equal(await folds.count(), 2, 'both parts fold when it ends')
      assert.deepEqual(await folds.locator('.chat__activity-label-text').allTextContents(),
        ['Worked for 2 min · 5 steps', 'Worked for 2 min · 6 steps'], 'both with the run\'s time at once')
      assert.equal(await page.getByText('Searched Memory').first().isVisible(), false, 'its steps are inside')
      assert.equal(await above.isVisible(), true, 'what the agent said last before the message stays')
      assert.ok(near(await top(), before), `the owner's message holds (${before} -> ${await top()})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

for (const viewport of SIZES) {
  test(`the moment a message lands mid-run moves and folds nothing (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'lead=1&upto=7')
    try {
      await wheel(page, 4000)
      const step = page.locator('.chat__reply:visible').getByText('mostly wiring').first()
      const top = async () => (await step.boundingBox()).y
      const before = await top()
      await page.evaluate(() => window.steerNow())
      await page.locator('.chat__msg--user:visible', { hasText: 'Keep the switch small' }).waitFor({ timeout: 30000 })
      await settled(page)
      await next(page)
      assert.equal(await page.locator('.chat__reply-fold:visible').count(), 0, 'the work above it stays open')
      assert.equal(await page.getByText('Searched Memory').first().isVisible(), true)
      assert.ok(near(await top(), before), `what was on screen holds (${before} -> ${await top()})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}
