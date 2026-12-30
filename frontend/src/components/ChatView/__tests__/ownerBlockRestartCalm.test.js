// Mounted contract for the restart question's calm: from Submit's press to the
// restarted Möbius, the entries the owner answered are one card, at one place
// and one size; only the words under Restart now change. The real App runs against
// ownerBlockRestart.fixture.jsx, and every frame is read.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'the mounted restart calm test')
const { skip } = shell

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]
const row = page => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')

async function withPage([, viewport, mobile], run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=restart&restart=1`)
    await page.waitForSelector('.owner-requests-row [data-request-id]', { timeout: 60000 })
    await settled(page)
    return await run(page)
  } finally { await context.close() }
}

// Each distinct frame: the cards (their entries, where they are in the
// transcript, their height), what the restart says, and the asked lines.
const watch = page => page.evaluate(() => {
  const frames = window.calmFrames = []
  const shown = node => node.checkVisibility({ checkVisibilityCSS: true })
  const read = () => {
    const scroller = [...document.querySelectorAll('.chat__scroll')].find(shown)
    if (scroller) {
      const top = scroller.getBoundingClientRect().top - scroller.scrollTop
      const cards = [...scroller.querySelectorAll('section.owner-requests')].filter(shown).map(node => ({
        entries: [...node.querySelectorAll('[data-request-id]')].map(entry => entry.dataset.requestId).join(' '),
        top: Math.round(node.getBoundingClientRect().top - top), height: Math.round(node.getBoundingClientRect().height),
      }))
      const frame = { cards, says: /Requesting the restart|Restarts once work finishes|Möbius restarted/.exec(scroller.textContent)?.[0] || '',
        traces: [...scroller.querySelectorAll('.owner-requests-row--aside')].filter(shown).length }
      if (JSON.stringify(frames.at(-1)) !== JSON.stringify(frame)) frames.push(frame)
    }
    requestAnimationFrame(read)
  }
  read()
})
const frames = page => page.evaluate(() => window.calmFrames)
const geometry = list => [...new Set(list.map(({ cards, traces }) => JSON.stringify({ cards, traces })))]

async function press(page, { answer }) {
  if (answer) await row(page).locator('[role="radio"]').filter({ hasText: 'Formal' }).click()
  await row(page).locator('[data-request-id="r-restart"]').getByText('Restart now', { exact: true }).click()
  await settled(page)
  // The press commits well after the answers, so every state between is drawn.
  await page.evaluate(() => { window.server.pressDelay = 250 })
  await watch(page)
  await row(page).locator('.qcard__submit').click()
  await page.waitForFunction(() => /Restarts once work finishes/.test(document.body.textContent), null, { timeout: 20000 })
  await settled(page)
}

async function restart(page) {
  await page.evaluate(() => window.server.restart())
  await page.waitForTimeout(1500)
  await page.evaluate(() => window.server.up())
  await page.waitForFunction(() => /Möbius restarted/.test(document.body.textContent), null, { timeout: 30000 })
  await settled(page)
}

for (const size of SIZES) {
  test(`an answer sent with Restart now stays one still card through the restart (${size[0]})`, { skip }, async () => {
    await withPage(size, async page => {
      await press(page, { answer: true })
      await shot(page, `calm-${size[0]}-requested.png`)
      await restart(page)
      await shot(page, `calm-${size[0]}-restarted.png`)
      const seen = await frames(page)
      assert.equal(geometry(seen).length, 1, `one card, one place, one size, no asked line: ${geometry(seen).join('\n')}`)
      assert.equal(seen[0].cards[0].entries, 'r-tone r-restart')
      assert.deepEqual(seen.map(frame => frame.says).filter((says, i, all) => says && says !== all[i - 1]),
        ['Requesting the restart', 'Restarts once work finishes', 'Möbius restarted'])
    })
  })

  test(`Restart now pressed beside an open question leaves the block whole until work resumes (${size[0]})`, { skip }, async () => {
    await withPage(size, async page => {
      await press(page, { answer: false })
      await restart(page)
      const seen = await frames(page)
      assert.equal(geometry(seen).length, 1, `nothing moves: ${geometry(seen).join('\n')}`)
      assert.equal(seen[0].cards[0].entries, 'r-tone r-restart')
      // The question can still be answered.
      await row(page).locator('[role="radio"]').filter({ hasText: 'Formal' }).click()
      assert.equal(await row(page).locator('.qcard__submit').isEnabled(), true)
    })
  })
}

test('the resumed turn leaves the press where it was made and takes only the open question along (desktop)', { skip }, async () => {
  await withPage(SIZES[1], async page => {
    await press(page, { answer: false })
    await restart(page)
    await page.evaluate(() => window.turn.start('resume-1'))
    await page.waitForFunction(() => window.blockState().live === null, null, { timeout: 20000 })
    assert.deepEqual((await frames(page)).at(-1).cards.map(card => card.entries), ['r-restart'], 'while it runs the question folds away')
    await page.evaluate(() => { window.turn.text('Restarted; carrying on. '); window.turn.end() })
    await page.waitForFunction(() => window.blockState().follows?.startsWith('Restarted; carrying'), null, { timeout: 20000 })
    await settled(page)
    assert.equal((await page.evaluate(() => window.blockState())).live, 'r-tone:offered')
    const { cards } = (await frames(page)).at(-1)
    assert.deepEqual(cards.map(card => card.entries), ['r-restart', 'r-tone'])
  })
})

// The page can see Möbius back (its readiness check passed) while its event
// stream is still waiting to reconnect, so the resumed turn's start event is
// lost; the reconnect's read of the chat must still find the turn.
test('a resumed turn that starts before the event stream reconnects still folds the question away (desktop)', { skip }, async () => {
  await withPage(SIZES[1], async page => {
    await press(page, { answer: false })
    await page.evaluate(() => window.server.restart())
    await page.evaluate(() => { window.server.up(); window.turn.start('resume-1') })
    await page.waitForFunction(() => window.blockState().live === null, null, { timeout: 20000 })
    assert.deepEqual((await frames(page)).at(-1).cards.map(card => card.entries), ['r-restart'])
  })
})

test('Restart now pressed in a block kept at an earlier reply leaves it whole there (desktop)', { skip }, async () => {
  await withPage(SIZES[1], async page => {
    await row(page).locator('[data-request-id="r-restart"]').getByText('Restart now', { exact: true }).click()
    // The owner is in the question while a turn runs and ends, so the block
    // stays where it was though its site moved on.
    await row(page).locator('[data-request-id="r-tone"] textarea').focus()
    await page.evaluate(() => window.turn.start('later-1'))
    await page.evaluate(() => { window.turn.text('One more note. '); window.turn.end() })
    await page.waitForFunction(() => /One more note/.test(document.body.textContent) && window.server.state.site === 'later-1', null, { timeout: 20000 })
    await settled(page)
    assert.equal((await page.evaluate(() => window.blockState())).repliesAfter, 1)
    await watch(page)
    await page.evaluate(() => document.querySelector('.owner-requests .qcard__submit').click())
    await page.waitForFunction(() => /Restarts once work finishes/.test(document.body.textContent), null, { timeout: 20000 })
    await page.evaluate(() => window.server.restart())
    await page.waitForTimeout(1500)
    await page.evaluate(() => window.server.up())
    await page.waitForFunction(() => /Möbius restarted/.test(document.body.textContent), null, { timeout: 30000 })
    await settled(page)
    const seen = await frames(page)
    assert.equal(geometry(seen).length, 1, `nothing moves: ${geometry(seen).join('\n')}`)
    assert.equal(seen[0].cards[0].entries, 'r-tone r-restart')
  })
})
