// Mounted contract for the owner's block across a restart and a wake-up
// (after a restart the block must not sit high up, above the resumed turn's
// replies). The real App runs in Chromium against the in-page
// fake backend ownerBlockRestart.fixture.jsx; all content is invented.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'the mounted restart block test')
const { skip } = shell

const PHONE = { width: 390, height: 844 }
const DESKTOP = { width: 1440, height: 900 }
const SIZES = [['phone', PHONE, true], ['desktop', DESKTOP, false]]

async function withPage(viewport, mobile, query, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=restart${query}`)
    await page.waitForSelector('.owner-requests-row [data-request-id]', { timeout: 60000 })
    return await run(page)
  } finally { await context.close() }
}

const block = page => page.evaluate(() => window.blockState())
const row = page => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
const until = (page, fn, arg) => page.waitForFunction(fn, arg, { timeout: 20000 })
const pick = (page, label) => row(page).locator('[role="radio"]').filter({ hasText: label }).click()

// A resumed turn runs and ends: the block as it writes, and after.
async function resumedTurn(page, id, words) {
  await page.evaluate(id => window.turn.start(id), id)
  await until(page, () => /Thinking/.test(document.body.textContent))
  await page.evaluate(words => window.turn.text(words), words)
  await until(page, words => window.blockState().follows?.startsWith(words.slice(0, 20)), words).catch(() => {})
  const running = await block(page)
  await page.evaluate(() => window.turn.end())
  await until(page, () => !document.querySelector('.chat__stop'))
  return { running, ended: await block(page) }
}

for (const [device, viewport, mobile] of SIZES) {
  test(`D1: after a Restart now press the question still open comes back last, below what the resumed turn writes (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&restart=1', async page => {
      await row(page).locator('[data-request-id="r-restart"]').getByText('Restart now', { exact: true }).click()
      await row(page).locator('.qcard__submit').click()
      await until(page, () => window.calls.restarts === 1)
      await page.waitForTimeout(300)
      const { running, ended } = await resumedTurn(page, 'wait-resume-1', 'Möbius restarted and the change is loaded. ')
      assert.equal(running.live, null, `aside while the resumed turn runs: ${JSON.stringify(running)}`)
      assert.equal(ended.live, 'r-tone:offered', JSON.stringify(ended))
      assert.match(ended.follows || '', /^Möbius restarted/, `the block follows the resumed reply: ${JSON.stringify(ended)}`)
      assert.equal(ended.repliesAfter, 0, JSON.stringify(ended))
    })
  })
}

test('D2: an option tapped as a turn starts keeps its pick, and the block stays last (phone)', { skip }, async () => {
  await withPage(PHONE, true, '', async page => {
    await row(page).locator('[role="radio"]').filter({ hasText: 'Formal' }).tap()
    const { running, ended } = await resumedTurn(page, 'helper-activity-1', 'The helper finished the link check. ')
    for (const seen of [running, ended]) {
      assert.equal(seen.live, 'r-tone:drafted', JSON.stringify(seen))
      assert.match(seen.follows || '', /^The helper finished/, JSON.stringify(seen))
    }
  })
})

// The owner's report: Submit, then a restart that lost the response, so the
// Submit never completed. Requests asked after it still end the chat.
test('a Submit whose response the restart lost, unread: the requests asked after the restart follow the latest reply (desktop)', { skip }, async () => {
  await withPage(DESKTOP, false, '&lose=1', async page => {
    await pick(page, 'Formal')
    await row(page).locator('.qcard__submit').click()
    await until(page, () => window.calls.answers === 1)
    await page.waitForTimeout(300)
    // The drain parks the answer's turn and the platform is away for longer
    // than the one read after the failure.
    await page.evaluate(() => { window.turn.text('Writing it formally. '); window.server.restart() })
    await page.waitForTimeout(1500)
    await page.evaluate(() => window.server.up())
    // After boot the parked turn resumes, asks a new question, and ends.
    await until(page, () => document.querySelector('.chat__reply')).catch(() => {})
    await page.waitForTimeout(3000)
    await page.evaluate(() => {
      window.turn.start('resume-1')
      window.turn.ask({ id: 'r-publish', key: 'publish', kind: 'question', revision: 1, prompt: 'Publish the notes today?',
        options: [{ id: '0', label: 'Today' }, { id: '1', label: 'Tomorrow' }] })
    })
    await until(page, () => window.turn.attached())
    await page.evaluate(() => { window.turn.text('Resumed after the restart; the notes read formally now. '); window.turn.end() })
    await until(page, () => window.blockState().live?.includes('r-publish'))
    await until(page, () => window.blockState().follows?.startsWith('Resumed after the restart')).catch(() => {})
    const ended = await block(page)
    assert.match(ended.follows || '', /^Resumed after the restart/, `the new request follows the latest reply: ${JSON.stringify(ended)}`)
    assert.equal(ended.repliesAfter, 0, JSON.stringify(ended))
    assert.equal(ended.error, null, 'the answers’ own record is drawn, so nothing says they weren’t sent')
  })
})

test('a Submit whose response was lost but whose answers were saved shows them recorded, never unsent, and sends them once (desktop)', { skip }, async () => {
  await withPage(DESKTOP, false, '&lose=1', async page => {
    await pick(page, 'Formal')
    // The draft is expected before Submit. Watch from the click itself,
    // before the handler runs, so unrelated pre-click mutations don't count.
    const submit = row(page).locator('.qcard__submit')
    await submit.evaluate(button => {
      button.addEventListener('click', () => {
        window.seen = { error: false, offered: false }
        new MutationObserver(() => {
          if (document.querySelector('.owner-requests__error')) window.seen.error = true
          if (document.querySelector('.owner-requests-row [data-request-id="r-tone"][data-state="drafted"]')) window.seen.offered = true
        }).observe(document.body, { subtree: true, childList: true, attributes: true })
      }, { capture: true, once: true })
    })
    await submit.click()
    await until(page, () => window.calls.answers === 1)
    // The response is lost, but the platform answers the read that follows.
    await page.evaluate(() => { window.server.restart(); window.server.up() })
    await until(page, () => document.querySelector('.owner-requests-record'))
    await page.waitForTimeout(1000)
    const now = await block(page)
    assert.equal(now.live, null, `nothing is left to answer: ${JSON.stringify(now)}`)
    assert.deepEqual(await page.evaluate(() => window.seen), { error: false, offered: false },
      'never shown unsent, never offered to send again')
    assert.match(await page.locator('.owner-requests-record').first().innerText(), /Formal/)
    assert.equal(await page.evaluate(() => window.calls.answers), 1)
  })
})

// The answers never committed, but the question answered was closed another
// way meanwhile (an agent withdrawal): a lost response is accepted only when
// the read after it finds the answers' own record, never because the
// questions are no longer open.
test('a Submit whose response was lost and whose answers were not saved is not taken as sent, even when its question closed meanwhile (desktop)', { skip }, async () => {
  await withPage(DESKTOP, false, '&restart=1&lose=1&withdrawn=1', async page => {
    await pick(page, 'Formal')
    await row(page).locator('.qcard__submit').click()
    await until(page, () => window.calls.answers === 1)
    await page.evaluate(() => { window.server.restart(); window.server.up() })
    await until(page, () => window.blockState().error)
    const now = await block(page)
    assert.match(now.error || '', /\S/, `the block says the answers were not sent: ${JSON.stringify(now)}`)
    assert.equal(now.live, 'r-restart:offered', 'the withdrawn question is gone; the restart is still offered')
    assert.equal(await page.locator('.owner-requests-record').count(), 0, 'no answer record is drawn')
    assert.equal(await page.evaluate(() => window.calls.answers), 1, 'and nothing is resent by itself')
  })
})

// The read after the lost response succeeded and
// found no record, so the answers are known not saved: text typed for a
// question that closed meanwhile moves to the message box, never lost.
test('a lost Submit whose answers the read found not saved moves the typed text of a question closed meanwhile to the message box (desktop)', { skip }, async () => {
  await withPage(DESKTOP, false, '&restart=1&lose=1&withdrawn=1', async page => {
    await row(page).locator('[data-request-id="r-tone"] textarea').fill('Keep it casual, zebra-marker')
    await row(page).locator('[data-request-id="r-tone"] textarea').evaluate(el => el.blur())
    await row(page).locator('.qcard__submit').click()
    await until(page, () => window.calls.answers === 1)
    await page.evaluate(() => { window.server.restart(); window.server.up() })
    await until(page, () => window.blockState().live === 'r-restart:offered')
    await page.waitForFunction(() => document.querySelector('[role="textbox"][aria-label="Message Möbius…"]')?.textContent.includes('zebra-marker'),
      null, { timeout: 5000 }).catch(() => {})
    assert.match(await page.getByRole('textbox', { name: 'Message Möbius…' }).textContent(), /Keep it casual, zebra-marker/,
      'the closed question\'s typed text is in the message box')
    assert.equal(await page.evaluate(() => window.calls.answers), 1, 'and nothing is resent by itself')
  })
})

// A page left with focus in the block (another app, the device asleep) and
// shown again while a turn runs: the draft and the block are as they were.
test('D4: a page hidden for minutes and shown again mid-turn keeps the block, its focus and its draft (desktop)', { skip }, async () => {
  await withPage(DESKTOP, false, '', async page => {
    await page.clock.install()
    const textarea = row(page).locator('textarea')
    await textarea.focus()
    await textarea.fill('Plainly')
    await page.evaluate(() => window.setHidden(true))
    // Asleep: the wall clock moves on, no timer fires.
    await page.clock.setSystemTime(Date.now() + 120000)
    await page.evaluate(() => window.turn.start('helper-activity-1'))
    await page.clock.runFor(50)
    await page.evaluate(() => window.setHidden(false))
    await page.clock.runFor(1000)
    const running = await block(page)
    assert.equal(running.live, 'r-tone:drafted', JSON.stringify(running))
    assert.equal(running.focused, true)
    await page.evaluate(() => { window.turn.text('The helper finished the link check. '); window.turn.end() })
    await page.clock.runFor(3000)
    const ended = await block(page)
    assert.match(ended.follows || '', /^The helper finished/, JSON.stringify(ended))
    assert.equal(ended.focused, true)
    assert.equal(await textarea.inputValue(), 'Plainly', 'the draft is kept')
  })
})
