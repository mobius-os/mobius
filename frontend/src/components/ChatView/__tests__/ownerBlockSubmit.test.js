// Submitting the block of open requests: the real App runs in Chromium over an
// in-page fake backend (ownerBlockSubmit.fixture.jsx). A partial Submit folds the
// unanswered entries away in its own frame, leaving their trace line: the block
// shrinks once there, and nothing moves after it. This suite holds the fold
// itself, older marks beside it, a failed Submit, a hidden pane and a Submit from
// inside an entry; ownerBlockSubmitTurn.test.js and ownerBlockSubmitFollow.test.js
// hold the rest (helpers in ownerBlockSubmitPage.js).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import { SIZES, FOLD_SIZES, submitPages, foldFrame, stillFrom, describeFrames } from './ownerBlockSubmitPage.js'

const shell = await mountedShell(() => 'ownerBlockSubmit.fixture.jsx', 'the mounted block-submit test')
const { skip } = shell
const openAndAnswer = submitPages(shell)

test('an older question mark stays through partial Submit, the new trace beside it from the fold frame (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'oldMark=1&delay=150&start=300&script=text@500', { every: false })
    assert.equal(await page.locator('.owner-requests-row--aside').count(), 1)
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.streamText), null, { timeout: 60000 })
    const frames = await page.evaluate(() => window.blockFrames.stop())
    const foldAt = foldFrame(frames)
    assert.ok(foldAt > 0, describeFrames(frames))
    assert.ok(frames.slice(foldAt).some(frame => frame.thinking && !frame.textSent), describeFrames(frames))
    assert.ok(frames.slice(0, foldAt).every(frame => frame.marks.length === 1), 'before Submit, only the prior mark')
    assert.ok(frames.slice(foldAt).every(frame => frame.marks.length === 2 && frame.toneMark),
      'from the fold frame on, the prior mark and the new trace line')
    assert.ok(frames.every(frame => frame.oldMark), 'the prior prompt mark survives through first text')
    for (const key of ['top', 'submitTop', 'scrollTop']) stillFrom(frames, key, foldAt)
    assert.ok((await page.locator('.owner-requests-row--aside').allTextContents()).some(text => text.includes('Who is the audience?')),
      'first text still retains the saved prompt mark')
  } finally { await context.close() }
})

test('an older mark at the same asking reply keeps its slot when a new mark appears (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'oldMarkSame=1&delay=150&start=300&script=text@1200', { every: false })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
    const frames = await page.evaluate(() => window.blockFrames.stop())
    const foldAt = foldFrame(frames)
    assert.ok(foldAt > 0)
    assert.ok(frames.every(frame => frame.oldMark), 'the older mark never disappears')
    // The fold may shift the view once (a bottom-held view clamps); after it
    // the older mark keeps its slot and the answered entry stays put.
    stillFrom(frames, 'publishTop', 0, foldAt)
    for (const key of ['publishTop', 'scrollTop']) stillFrom(frames, key, foldAt)
    assert.ok(frames.slice(foldAt).every(frame => frame.marks[0] === frames[foldAt].marks[0]), 'the older mark retains its slot')
    assert.ok(frames.slice(foldAt).every(frame => frame.marks.length === 2 && frame.toneMarkAfterAnswer),
      'one old and one new mark, the new one after the answered block, from the fold frame')
  } finally { await context.close() }
})

// A partial Submit at the bottom of the chat, read every frame from the press
// through first text and turn end: the unanswered entry folds away in the
// Submit frame and its trace line is drawn there, below the greyed answered
// block; after that frame nothing moves in the document (the view only
// follows the bottom); first text changes nothing; at turn end the question
// comes back at the end, with its draft.
for (const [device, viewport, mobile] of FOLD_SIZES) {
  test(`partial Submit folds the unanswered question at once, leaving its trace, and nothing moves after (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await page.addInitScript(() => localStorage.setItem('qa-draft:asks:owner-requests', JSON.stringify({ version: 1,
        drafts: { 'r-tone': { revision: 0, selected: [], text: 'Keep this tone note' } }, files: [] })))
      await openAndAnswer(page, 'delay=150&start=300&script=text@1200', { every: false, follow: true })
      const textarea = page.locator('.owner-requests-row [data-request-id="r-title"] textarea')
      await textarea.fill('Spring release')
      // Blurred: the block is in its grace period, which Submit ends.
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
      await page.waitForFunction(() => document.querySelector('.owner-requests-row [data-request-id="r-tone"] textarea'), null, { timeout: 10000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())

      const foldAt = foldFrame(frames)
      const textAt = frames.findIndex(frame => frame.text)
      const thinkingAt = frames.findIndex(frame => frame.thinking)
      assert.ok(foldAt > 0 && thinkingAt >= foldAt && textAt > thinkingAt, `fold, Thinking, then text: ${foldAt} ${thinkingAt} ${textAt}`)
      // Before the press, nothing changes; the trace is not there yet.
      assert.ok(frames.slice(0, foldAt).every(frame => frame.toneVisible && !frame.toneMark))
      // The Submit frame: the entry is gone and its trace is drawn, after the
      // greyed answered block, the answered entries in their places.
      const fold = frames[foldAt]
      assert.ok(fold.toneMark && fold.toneMarkAfterAnswer, 'the trace line is drawn in the Submit frame, below the answered block')
      assert.equal(fold.sent, true, 'the answered block reads Submitted in the Submit frame')
      assert.equal(fold.answeredDocTop, frames[0].answeredDocTop, 'the answered entry above the fold keeps its place')
      assert.ok(fold.titleDocTop < frames[0].titleDocTop, 'the answered entry below the fold moves up by what folded')
      assert.ok(fold.cardHeight < frames[0].cardHeight, 'the block shrinks in the Submit frame')
      // After it, through Thinking, first text and until the turn ends,
      // nothing moves in the document and the view only follows the bottom.
      const during = frames.slice(foldAt, endAt)
      assert.ok(during.every(frame => !frame.toneVisible && frame.toneMark && frame.toneMarkCount === 1 && frame.toneMarkAfterAnswer),
        'the question stays folded into its one trace line')
      for (const key of ['answeredDocTop', 'titleDocTop', 'toneMarkDocTop', 'cardHeight']) stillFrom(frames, key, foldAt, endAt)
      // The view holds the reader's place (the entry worked in), or follows
      // the bottom: it never scrolls back.
      assert.ok(during.every((frame, i) => !i || frame.scrollTop >= during[i - 1].scrollTop), 'the view never scrolls back')
      assert.ok(during.every(frame => !frame.arrow), 'no jump-to-latest arrow appears')
      // First text changes nothing about the block or its trace.
      for (const key of ['answeredDocTop', 'titleDocTop', 'toneMarkDocTop', 'cardHeight', 'toneMark']) {
        assert.equal(frames[textAt][key], frames[textAt - 1][key], `${key} is unchanged at first text`)
      }
      // Turn end: the open question is back at the end, its draft intact,
      // and its one trace stays where it was asked.
      const last = frames.at(-1)
      assert.ok(last.toneVisible && last.openBlockAfterReply, 'the reopened block follows the finished reply')
      assert.equal(last.toneMarkCount, 1, 'one trace for the question, not a second')
      const open = page.locator('.owner-requests-row:not(.owner-requests-row--aside)')
      assert.equal(await open.locator('[data-request-id="r-tone"] textarea').inputValue(), 'Keep this tone note')
      assert.equal(await open.evaluate(row => {
        const rows = [...row.parentElement.children]
        return rows.slice(rows.indexOf(row) + 1).some(node => node.querySelector('.chat__text, .owner-requests'))
      }), false, 'the reopened block is the last thing in the conversation')
    } finally { await context.close() }
  })
}

// The block minimises on Submit's press. On a
// slow answer (800ms) every frame from the press is sampled: the unanswered
// question folds into its trace in the first frame after the press, the
// answered entry stays where it was, greyed, until the record replaces it at
// the same place with no frame in between.
// The answers' commit publishes the run's start and the new list before the
// response that carries the record, as the server does.
for (const [device, viewport, mobile] of FOLD_SIZES) {
  test(`the fold is in the press's own frame, and the record replaces the sent entry with no flash (${device})`, { skip }, async () => {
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
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.record), null, { timeout: 20000 })
      await settled(page)
      const { pressAt, framesBeforePress } = await page.evaluate(() => ({ pressAt: window.pressAt, framesBeforePress: window.framesBeforePress }))
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const before = frames.slice(0, framesBeforePress)
      const after = frames.slice(framesBeforePress)
      assert.ok(before.length && before.every(frame => frame.toneVisible && !frame.toneMark), 'before the press the question is open')
      const fold = after[0]
      process.stderr.write(`press-to-fold: first frame ${fold.t - pressAt}ms after the press\n`)
      assert.ok(!fold.toneVisible && fold.toneMark && fold.toneMarkAfterAnswer, `folded into its trace in the press's frame: ${JSON.stringify(fold)}`)
      assert.equal(fold.record, false, 'before the server answered')
      assert.equal(fold.publishState, 'sending')
      assert.equal(fold.publishOpacity, after.at(-1).publishOpacity, 'greyed as sent, as its record is')
      const recordAt = after.findIndex(frame => frame.record)
      assert.ok(after[recordAt].t - pressAt >= 700, 'the record arrives with the response')
      assert.ok(after.every(frame => frame.answeredDocTop === fold.answeredDocTop), 'the answered entry never moves')
      assert.ok(after.every(frame => frame.toneMark && frame.toneMarkDocTop === fold.toneMarkDocTop), 'the trace never moves')
      assert.ok(after.every(frame => frame.publishState === 'sending' || frame.record), 'no frame without the answered entry')
    } finally { await context.close() }
  })
}

// A typed reply leaves an approval open, and its record names the same request.
// That record is no answer to it: the approval pressed later stays drawn, as
// sent, until its own record takes its place.
for (const [device, viewport, mobile] of FOLD_SIZES) {
  test(`an approval replied to before stays drawn from its Submit to its own record (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'one=1&replied=1&delay=600&start=300&script=text@900', { every: false })
      await page.evaluate(() => {
        window.blockFrames.start()
        document.querySelector('.owner-requests-row .qcard__submit').click()
      })
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.records === 2 || frame.streamText), null, { timeout: 20000 })
      await settled(page)
      const frames = (await page.evaluate(() => window.blockFrames.stop())).slice(1)
      const shown = frames.map(frame => `${frame.records}+${frame.publishState || '-'}`)
      assert.deepEqual([...new Set(shown)], ['1+sending', '2+-'], 'the sent approval beside the older reply, then its record in its place')
    } finally { await context.close() }
  })
}

test('a failed Submit folds on the press and brings every entry back as it was, with the error (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: FOLD_SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'fail=1&delay=600', { every: false })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => { window.framesBeforePress = window.blockFrames.frames.length; document.querySelector('.owner-requests-row .qcard__submit').click() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row .owner-requests__error'), null, { timeout: 20000 })
    await settled(page)
    const framesBeforePress = await page.evaluate(() => window.framesBeforePress)
    const frames = (await page.evaluate(() => window.blockFrames.stop())).slice(framesBeforePress)
    assert.ok(!frames[0].toneVisible && frames[0].toneMark, 'folded in the press frame')
    const last = frames.at(-1)
    assert.ok(last.toneVisible && !last.toneMark, 'the unanswered question is back, its trace gone')
    assert.equal(last.publishState, 'drafted', 'the answer is back as a draft')
    assert.equal(last.record, false)
    assert.match(last.error, /weren’t sent/)
    assert.equal(await page.locator('.owner-requests-row [data-request-id="r-publish"] [aria-checked="true"]').count(), 1, 'its pick is kept')
  } finally { await context.close() }
})

// The pane is hidden (Settings covers the chat panes, which stay mounted)
// while a slow answer is on its way, and shown again: the
// response still ends the fold, and its newer list is applied while hidden,
// so the answered question never reads as open again on return; the record
// stands and the open question returns at the turn's end.
test('a pane hidden while its answers are on their way settles the fold when shown again (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: FOLD_SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'delay=1500&start=300', { every: false })
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    assert.equal(await page.locator('.owner-requests-row [data-request-id="r-tone"]').count(), 0, 'folded on the press')
    // Settings paints over the chat panes; the chat stays mounted, hidden.
    await page.evaluate(() => document.querySelector('[aria-label="Settings shortcut"]').click())
    await page.waitForFunction(() => document.body.innerText.includes('Accounts'), null, { timeout: 10000 })
    await settled(page)
    await page.evaluate(() => window.blockFrames.start())
    await page.goBack()
    await page.waitForFunction(() => document.querySelector('.owner-requests-record [data-request-id="r-publish"]')?.checkVisibility?.(), null, { timeout: 20000 })
    const frames = await page.evaluate(() => window.blockFrames.stop())
    assert.ok(frames.length > 0, 'frames were sampled after Back')
    assert.ok(frames.every(frame => frame.publishState !== 'offered'),
      `the answered question never reads as open: ${JSON.stringify(frames.map(frame => [frame.publishState, frame.record]))}`)
    await page.evaluate(() => window.endTurn())
    await page.waitForFunction(() => document.querySelector('.owner-requests-row [data-request-id="r-tone"]')?.checkVisibility?.(), null, { timeout: 10000 })
    await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [data-request-id="r-tone"] [role="radio"]')][0].click())
    assert.equal(await page.locator('.owner-requests-row:visible .qcard__submit').isDisabled(), false, 'Submit is usable again')
  } finally { await context.close() }
})

// Submit while the owner is in an unanswered entry (Enter in its empty
// reply box): being in it keeps that entry live and on screen, with its draft.
test('a Submit made from inside an unanswered entry keeps that entry on screen, focused and editable (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: FOLD_SIZES[1][1] })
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
