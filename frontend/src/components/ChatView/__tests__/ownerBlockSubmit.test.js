// Submitting the block of open requests: the real App runs in Chromium over an
// in-page fake backend (ownerBlockSubmit.fixture.jsx). From Submit's press the
// answers are their record, in their place; what is still open steps aside for
// the turn that follows, unless the owner is answering it. This suite holds that split,
// a failed Submit, a hidden pane and a Submit from
// inside an entry; ownerBlockSubmitTurn.test.js and ownerBlockSubmitFollow.test.js
// hold the rest (helpers in ownerBlockSubmitPage.js).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import { SIZES, OWNER_SIZES, submitPages, pressFrame, stillFrom, describeFrames } from './ownerBlockSubmitPage.js'

const shell = await mountedShell(() => 'ownerBlockSubmit.fixture.jsx', 'the mounted block-submit test')
const { skip } = shell
const openAndAnswer = submitPages(shell)

// A partial Submit at the bottom of the chat, read every frame from the press
// through first text and the turn's end.
for (const [device, viewport, mobile] of OWNER_SIZES) {
  test(`after a partial Submit a question with a reply begun stays, below the answer and what the turn writes (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await page.addInitScript(() => localStorage.setItem('qa-draft:asks:owner-requests', JSON.stringify({ version: 1,
        drafts: { 'r-tone': { revision: 0, selected: [], text: 'Keep this tone note' } }, files: [] })))
      await openAndAnswer(page, 'delay=150&start=300&script=text@1200', { every: false, follow: true })
      const textarea = page.locator('.owner-requests-row [data-request-id="r-title"] textarea')
      await textarea.fill('Spring release')
      await textarea.evaluate(el => el.blur())
      assert.match(await page.locator('.owner-requests-row .qcard__submit').textContent(), /2 of 3/)
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      // A tap on the phone (its touch press keeps a pan's gesture until its
      // click), a mouse click on the desktop.
      const at = [button.x + button.width / 2, button.y + button.height / 2]
      await (mobile ? page.touchscreen.tap(...at) : page.mouse.click(...at))
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
      await settled(page)
      const endAt = await page.evaluate(() => window.blockFrames.frames.length)
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(() => !document.querySelector('.chat__stop'), null, { timeout: 10000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())

      const pressAt = pressFrame(frames)
      const textAt = frames.findIndex(frame => frame.text)
      const thinkingAt = frames.findIndex(frame => frame.thinking)
      assert.ok(pressAt > 0 && thinkingAt >= pressAt && textAt > thinkingAt, `press, Thinking, then text: ${pressAt} ${thinkingAt} ${textAt}`)
      assert.ok(frames.every(frame => frame.toneVisible && frame.publishCount === 1), 'every question is drawn, once, in every frame')
      assert.ok(frames.every(frame => frame.openLast), 'and what is open ends the chat')
      stillFrom(frames, 'answeredDocTop', 0)
      stillFrom(frames, 'titleDocTop', pressAt)
      assert.ok(frames.every((frame, i) => !i || frame.scrollTop >= frames[i - 1].scrollTop), `the view never scrolls back: ${describeFrames(frames)}`)
      assert.ok(frames.slice(0, endAt).every(frame => !frame.arrow), `no arrow down to the open question while the turn runs: ${describeFrames(frames)}`)
      assert.ok(frames.filter(frame => frame.text).every(frame => !frame.replyTextVisible || frame.openBlockAfterReply), 'the reply is written above it')
      assert.ok(frames.every(frame => frame.marks.length === 0), 'and no mark of an ask is drawn beside its card')
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id="r-tone"] textarea').inputValue(), 'Keep this tone note')
    } finally { await context.close() }
  })
}

// On a slow answer (800ms) every frame from the press is sampled: the answer
// is its record in the first frame after the press, before the server
// answered, and the saved record takes over with nothing to see but its word.
for (const [device, viewport, mobile] of OWNER_SIZES) {
  test(`the answer is its record from the press's own frame, and the saved one replaces it with no flash (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=800&start=300&script=text@1500', { every: false })
      await page.evaluate(() => window.blockFrames.start())
      await settled(page)
      await page.evaluate(() => {
        window.pressAt = performance.now()
        window.framesBeforePress = window.blockFrames.frames.length
        document.querySelector('.owner-requests-row .qcard__submit').click()
      })
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.sent), null, { timeout: 20000 })
      await settled(page)
      const { pressAt, framesBeforePress } = await page.evaluate(() => ({ pressAt: window.pressAt, framesBeforePress: window.framesBeforePress }))
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const after = frames.slice(framesBeforePress)
      const press = after[0]
      process.stderr.write(`press-to-record: first frame ${press.t - pressAt}ms after the press\n`)
      assert.ok(press.record && !press.sent && !press.toneVisible, `sent at once: ${JSON.stringify(press)}`)
      const savedAt = after.findIndex(frame => frame.sent)
      assert.ok(after[savedAt].t - pressAt >= 700, 'Submitted comes with the response')
      assert.ok(after.every(frame => frame.publishCount === 1 && frame.publishOpacity === press.publishOpacity), 'one greyed answer in every frame')
      stillFrom(frames, 'answeredDocTop', 0)
      stillFrom(after, 'cardHeight', 0)
    } finally { await context.close() }
  })
}

// A typed reply leaves an approval open, and its record names the same request.
// That record is no answer to it: the approval pressed later has a record of
// its own, from the press.
for (const [device, viewport, mobile] of OWNER_SIZES) {
  test(`an approval replied to before stays drawn from its Submit to its own record (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'one=1&replied=1&delay=600&start=300&script=text@900', { every: false })
      await page.evaluate(() => {
        window.blockFrames.start()
        document.querySelector('.owner-requests-row .qcard__submit').click()
      })
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.records === 2 && frame.streamText), null, { timeout: 20000 })
      await settled(page)
      const frames = (await page.evaluate(() => window.blockFrames.stop())).slice(1)
      const shown = frames.map(frame => `${frame.records}+${frame.publishState || '-'}`)
      assert.deepEqual([...new Set(shown)], ['2+-'], 'the sent approval beside the older reply')
    } finally { await context.close() }
  })
}

test('a failed Submit brings every answer back to the block as it was, with the error (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: OWNER_SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'fail=1&delay=600', { every: false })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => { window.framesBeforePress = window.blockFrames.frames.length; document.querySelector('.owner-requests-row .qcard__submit').click() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row .owner-requests__error'), null, { timeout: 20000 })
    await settled(page)
    const framesBeforePress = await page.evaluate(() => window.framesBeforePress)
    const frames = (await page.evaluate(() => window.blockFrames.stop())).slice(framesBeforePress)
    assert.ok(frames[0].record && !frames[0].toneVisible, 'sent in the press frame')
    assert.ok(frames.every(frame => frame.publishCount === 1 && frame.toneVisible === !frame.record), 'the answer is drawn once in every frame, and the other question comes back with it')
    const last = frames.at(-1)
    assert.equal(last.toneVisible, true)
    assert.equal(last.publishState, 'drafted', 'the answer is back as a draft')
    assert.equal(last.record, false)
    assert.match(last.error, /weren’t sent/)
    assert.equal(await page.locator('.owner-requests-row [data-request-id="r-publish"] [aria-checked="true"]').count(), 1, 'its pick is kept')
    stillFrom(frames, 'answeredDocTop', 0)
    assert.equal(await page.evaluate(() => document.querySelector('.chat__scroll:has(.owner-requests-row) .spacer-dynamic').offsetHeight), 0, 'no blank room is left below')
  } finally { await context.close() }
})

// The pane is hidden (Settings covers the chat panes, which stay mounted)
// while a slow answer is on its way, and shown again: the response's newer
// list is applied while hidden, so the answered question never reads as open
// again on return, and the question left open is still there to answer.
test('a pane hidden while its answers are on their way shows them recorded when shown again (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: OWNER_SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'delay=1500&start=300', { every: false })
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    assert.equal(await page.locator('.owner-requests-row [data-request-id="r-publish"]:visible').count(), 0, 'sent on the press')
    // Settings paints over the chat panes; the chat stays mounted, hidden.
    await page.evaluate(() => document.querySelector('[aria-label="Settings shortcut"]').click())
    await page.waitForFunction(() => document.body.innerText.includes('Accounts'), null, { timeout: 10000 })
    await settled(page)
    await page.evaluate(() => window.blockFrames.start())
    await page.goBack()
    await page.waitForFunction(() => document.querySelector('.owner-requests-record [data-request-id="r-publish"]')?.checkVisibility?.(), null, { timeout: 20000 })
    const frames = await page.evaluate(() => window.blockFrames.stop())
    assert.ok(frames.length > 0, 'frames were sampled after Back')
    assert.ok(frames.every(frame => frame.publishState === null),
      `the answered question never reads as open: ${JSON.stringify(frames.map(frame => [frame.publishState, frame.record]))}`)
    await page.evaluate(() => window.endTurn())
    await page.locator('.owner-requests-row:visible [data-request-id="r-tone"]').waitFor({ timeout: 20000 })
    await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [data-request-id="r-tone"] [role="radio"]')][0].click())
    assert.equal(await page.locator('.owner-requests-row:visible .qcard__submit').isDisabled(), false, 'Submit is usable again')
  } finally { await context.close() }
})

// Submit while the owner is in an unanswered entry (Enter in its empty
// reply box): being in it keeps that entry live and on screen, with its draft.
test('a Submit made from inside an unanswered entry keeps that entry on screen, focused and editable (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: OWNER_SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'delay=400&start=300&script=text@1500', { every: false })
    const box = page.locator('.owner-requests-row [data-request-id="r-title"] textarea')
    await box.focus()
    await page.evaluate(() => window.blockFrames.start())
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.record), null, { timeout: 20000 })
    await page.waitForFunction(() => document.body.textContent.includes('Publishing the notes now'), null, { timeout: 20000 })
    await settled(page)
    const frames = await page.evaluate(() => window.blockFrames.stop())
    assert.ok(frames.every(frame => frame.titleVisible && frame.titleOnScreen && frame.titleFocused),
      `the entry stays drawn, on screen and focused: ${JSON.stringify(frames.map(frame => [frame.titleVisible, frame.titleOnScreen, frame.titleFocused]))}`)
    await page.keyboard.type('Spring')
    assert.equal(await box.inputValue(), 'Spring', 'and still takes the draft')
  } finally { await context.close() }
})
