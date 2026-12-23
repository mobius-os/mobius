// Submitting the block of open requests moves nothing: the real App runs in
// Chromium over an in-page fake backend (ownerBlockSubmit.fixture.jsx), the
// chat sits at its bottom with the block just above the asking reply's footer,
// and the block's top is read every frame from the press until the turn's
// first text, at phone and desktop sizes,
// with every entry answered and with only one. A partial Submit folds the
// unanswered entries away in its own frame, leaving their trace line: the
// block shrinks once there, and nothing moves after it. The started turn's own reads
// answer 300ms late, so the time between the answer's response and the
// Thinking row spans many frames.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { DESKTOP_DENSITY, densityRound } from '../../../lib/desktopDensity.js'
import { mountedShell, settled, shot } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockSubmit.fixture.jsx', 'the mounted block-submit test')
const { skip } = shell

// Open the chat at its bottom and answer the block (every entry, or only the
// approval). `follow` first scrolls up and back down, so the reader follows
// the bottom as one who read the question there does.
async function openAndAnswer(page, query, { every, follow = false, requireScroll = true, clock = false }) {
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  // The page's clock, for a test that runs out the 30-second grace.
  if (clock) await page.clock.install()
  await page.goto(`${shell.origin}/shell/?chat=asks&${query}`)
  await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
  // The open settles (scroll restoration, the stream-open reconcile).
  if (requireScroll) await page.waitForFunction(() => {
    const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
    return scroller && scroller.scrollHeight > scroller.clientHeight
      && Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
  }, null, { timeout: 60000 })
  await settled(page)
  if (!requireScroll) await page.evaluate(() => {
    const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
    if (scroller) scroller.scrollTop = scroller.scrollHeight
  })
  if (follow) {
    const box = await page.locator('.chat__scroll:has(.owner-requests-row)').boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + 200)
    await page.mouse.wheel(0, -300)
    await settled(page)
    await page.mouse.wheel(0, 3000)
    await settled(page)
  }
  const choose = label => page.evaluate(text => [...document.querySelectorAll('.owner-requests-row [role="radio"]')]
    .find(option => option.textContent.includes(text)).click(), label)
  await choose('Publish')
  if (every) {
    await choose('Plain and friendly')
    await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
    await page.evaluate(() => document.activeElement?.blur())
  }
  await settled(page)
  const atBottom = await page.evaluate(() => {
    const scroller = document.querySelector('.owner-requests-row').closest('.chat__scroll')
    return Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
  })
  assert.ok(atBottom, 'the chat is at its bottom, the asking reply’s footer below the block')
  assert.ok(await page.locator('.owner-requests-row + .chat__reply--foot').count(), 'the footer follows the block')
}

// The frame Submit folded the unanswered entries in (r-tone is one of them).
const foldFrame = frames => frames.findIndex(frame => !frame.toneVisible)
// Every frame from `from` (inclusive) to `to` (exclusive) has one value of `key`.
const stillFrom = (frames, key, from, to = frames.length) => {
  const values = [...new Set(frames.slice(from, to).map(frame => frame[key]))]
  const runs = frames.slice(0, to).map(frame => `${frame[key]}/${frame.scrollTop}/${frame.bottomGap}/${frame.mode}`)
    .reduce((list, item) => (list.at(-1)?.[0] === item ? (list.at(-1)[1] += 1, list) : [...list, [item, 1]]), [])
    .map(([item, count]) => `${item}x${count}`).join(' ')
  assert.deepEqual(values, [frames[from][key]], `${key} stays still from frame ${from}: ${runs}`)
}

const describeFrames = frames => frames.map(frame => `${frame.top}${frame.footer ? 'F' : ''}${frame.thinking ? 'T' : ''}${frame.text ? 'X' : ''}`).join(' ')


const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]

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

// The owner's phone and desktop sizes for the fold contract.
const FOLD_SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]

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
        document.querySelector('.owner-requests-row .qcard__submit').click()
      })
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.record), null, { timeout: 20000 })
      await settled(page)
      const pressAt = await page.evaluate(() => window.pressAt)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const before = frames.filter(frame => frame.t < pressAt)
      const after = frames.filter(frame => frame.t >= pressAt)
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

test('a failed Submit folds on the press and brings every entry back as it was, with the error (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: FOLD_SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'fail=1&delay=600', { every: false })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => { window.pressAt = performance.now(); document.querySelector('.owner-requests-row .qcard__submit').click() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row .owner-requests__error'), null, { timeout: 20000 })
    await settled(page)
    const pressAt = await page.evaluate(() => window.pressAt)
    const frames = (await page.evaluate(() => window.blockFrames.stop())).filter(frame => frame.t >= pressAt)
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

// The most common sequence: the owner types the last answer and presses
// Submit straight from that entry, with no blur and no scroll first. A reader
// at the bottom stays at the bottom and keeps following, as after a send.
for (const [device, viewport, mobile] of FOLD_SIZES) {
  test(`Submit straight from a focused entry at the bottom stays at the bottom and keeps following (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=thinking@400,text@1500', { every: false })
      await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
      assert.ok(await page.evaluate(() => document.activeElement?.matches('.owner-requests-row textarea')), 'the entry keeps focus')
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      const at = [button.x + button.width / 2, button.y + button.height / 2]
      await (mobile ? page.touchscreen.tap(...at) : page.mouse.click(...at))
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const foldAt = foldFrame(frames)
      const textAt = frames.findIndex(frame => frame.text)
      assert.ok(foldAt > 0 && textAt > foldAt, `fold, then text: ${foldAt} ${textAt}`)
      assert.ok(frames.slice(foldAt, textAt).some(frame => frame.thinking), 'Thinking came between')
      const gaps = frames.map(frame => `${frame.bottomGap}${frame.arrow ? 'A' : ''}/${frame.mode}`).join(' ')
      // The frame sampler reads layout in requestAnimationFrame, before the
      // follow observer of that same frame: a sampled step of growth is
      // followed before it paints, so no gap outlives one sample.
      assert.equal(frames[foldAt].bottomGap, 0, `the fold frame is at the bottom: ${gaps}`)
      assert.ok(frames.every((frame, i) => frame.bottomGap <= 1 || (frames[i + 1] && frames[i + 1].bottomGap <= 1)),
        `the view stays at the bottom: ${gaps}`)
      assert.ok(frames.every(frame => !frame.arrow), `no jump-to-latest arrow appears: ${gaps}`)
      assert.ok(frames.slice(foldAt).every(frame => frame.toneMark && !frame.toneVisible), 'the trace is there from the fold frame')
      assert.equal(frames.at(-1).mode, 'FOLLOW_BOTTOM', 'the reader keeps following the reply')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of FOLD_SIZES) {
  test(`a question closing message as first text changes nothing about the folded block (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=question@1800', { every: false })
      await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
      await page.evaluate(() => document.activeElement?.blur())
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      await page.mouse.click(button.x + button.width / 2, button.y + button.height / 2)
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.questionMessageText), null, { timeout: 60000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const foldAt = foldFrame(frames)
      const textAt = frames.findIndex(frame => frame.questionMessageText)
      assert.ok(foldAt > 0 && textAt > foldAt)
      assert.ok(frames.slice(foldAt, textAt).some(frame => frame.thinking), 'Thinking came between')
      assert.ok(frames.slice(foldAt).every(frame => frame.toneMark && !frame.toneVisible), 'the trace is there from the fold frame')
      for (const key of ['answeredDocTop', 'titleDocTop', 'toneMarkDocTop', 'cardHeight']) stillFrom(frames, key, foldAt)
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`one answered entry keeps its card and Submitted footer through the first DOM text (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'one=1&delay=150&start=300&script=text@2000', { every: false, requireScroll: false })
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      await page.mouse.click(button.x + button.width / 2, button.y + button.height / 2)
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const firstTextAt = frames.findIndex(frame => frame.text)
      assert.ok(firstTextAt > 0)
      const beforeText = frames.slice(0, firstTextAt)
      assert.ok(beforeText.some(frame => frame.thinking), 'the single answered entry stays beside Thinking')
      assert.ok(beforeText.some(frame => frame.sent), 'Submitted is observed before the first text')
      for (const key of ['top', 'publishTop', 'submitTop', 'scrollTop']) {
        assert.deepEqual([...new Set(beforeText.map(frame => frame[key]))], [frames[0][key]],
          `${key} does not move in any frame before visible reply text`)
      }
      assert.ok(beforeText.every(frame => frame.marks.length === 0), 'no trace row appears before first text')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`partial answer remains in place and the reply never disappears across the turn end (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@1200', { every: false, follow: true, clock: true })
      await shot(page, `plain-before-${device}.png`)
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      // Until the follow-bottom controller settles after the reply's first text.
      await settled(page)
      // First text is the first DOM text (the stream reveals it a character
      // per frame); the full phrase only marks the reply as painted.
      const firstText = await page.evaluate(() => window.blockFrames.frames.findIndex(frame => frame.text))
      const firstVisible = await page.evaluate(() => window.blockFrames.frames.findIndex(frame => frame.replyTextVisible))
      const endAt = await page.evaluate(() => window.blockFrames.frames.length)
      const compactBefore = await page.evaluate(() => window.compactReads)
      await page.evaluate(() => window.endTurn())
      await settled(page)
      await page.clock.fastForward(30500)
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      await shot(page, `plain-end-${device}.png`)
      // From the Submit frame (the fold) until the turn ends, the view only
      // follows the bottom as the reply grows.
      const foldAt = foldFrame(frames)
      const answerFrames = frames.slice(foldAt, endAt)
      assert.ok(foldAt > 0 && firstText > foldAt && endAt > firstText + 1)
      assert.ok(frames.slice(firstVisible).every(frame => frame.replyTextVisible), 'the painted reply never disappears at turn end')
      assert.ok(answerFrames.every((frame, i) => !i || frame.scrollTop >= answerFrames[i - 1].scrollTop),
        'following the bottom, the view only scrolls down from Submit to turn end')
      // The reopened block comes back below the finished reply: following
      // the bottom, turn end only scrolls down.
      const endFrames = frames.slice(endAt)
      const back = endFrames.findIndex((frame, i) => i > 0 && frame.scrollTop < endFrames[i - 1].scrollTop)
      assert.equal(back, -1, `following the bottom, turn end only scrolls down: ${JSON.stringify(endFrames.slice(Math.max(0, back - 1), back + 2).map(f => ({ t: f.t, scrollTop: f.scrollTop, scrollHeight: f.scrollHeight, tail: f.tail })))}`)
      assert.ok(await page.evaluate(before => window.compactReads > before, compactBefore), 'a compact transcript refetch arrived after the stream ended')
      const idleFrames = frames.slice(endAt).filter(frame => frame.toneVisible)
      assert.ok(idleFrames.length, 'the remaining question reopens after the newly finished reply')
      assert.ok(idleFrames.every(frame => frame.openBlockAfterReply),
        `every frame that reopens the block places it after the finished reply, including past 30 seconds: ${JSON.stringify(idleFrames.filter(f => !f.openBlockAfterReply).slice(0,5).map(f => ({t:f.t,tail:f.tail,replyTextVisible:f.replyTextVisible,thinking:f.thinking,scrollTop:f.scrollTop})))}`)
      assert.ok(frames.filter(frame => frame.answeredDocTop != null)
        .every(frame => Math.abs(frame.answeredDocTop - frames[0].answeredDocTop) <= 2),
      'the answered entry remains at one document coordinate through turn end; only follow scrolling moves it on screen')
      assert.ok(frames.slice(foldAt).every(frame => frame.toneMark && frame.toneMarkAfterAnswer),
      'the same-origin mark stays after the answered card from the Submit frame through turn end')
      assert.ok(frames.slice(foldAt).filter(frame => !frame.toneVisible && frame.afterCardGap != null)
        .every(frame => frame.afterCardGap <= 32),
      'from the Submit frame the trace follows the compact answered card, with no blank held row')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a terminal saved correction replaces the streamed wording (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@700&canonicalWording=1', { every: false })
      await page.locator('.owner-requests-row .qcard__submit').click()
      await page.waitForFunction(() => document.body.textContent.includes('Publishing the notes now'), null, { timeout: 60000 })
      const before = await page.evaluate(() => window.compactReads)
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(value => window.compactReads > value, before, { timeout: 10000 })
      await page.waitForFunction(() => [...document.querySelectorAll('.chat__reply .chat__text')]
        .some(node => node.textContent.includes('The canonical reply uses corrected wording.')), null, { timeout: 10000 })
      assert.equal(await page.locator('.chat__reply .chat__text').filter({ hasText: 'Publishing the notes now' }).count(), 0,
        'the stream handoff no longer overrides the terminal saved correction')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a scrolled-up answer has no post-text gap or document-position change (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@700', { every: false })
      await page.evaluate(() => {
        const scroller = document.querySelector('.owner-requests-row').closest('.chat__scroll')
        scroller.scrollTop -= 120
        scroller.dispatchEvent(new Event('scroll'))
      })
      await settled(page)
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      assert.ok(frames.every(frame => frame.answeredDocTop == null
        || Math.abs(frame.answeredDocTop - frames[0].answeredDocTop) <= 2), 'the answered entry stays at one document coordinate')
      assert.ok(frames.filter(frame => frame.replyTextVisible && frame.afterCardGap != null)
        .every(frame => frame.afterCardGap <= 32), 'the trace and reply immediately follow the answered card')
    } finally { await context.close() }
  })
}

// The block as drawn: raised above the page, round chips for one choice and
// square ones (a tick once chosen) for several with a quiet hint, a compact
// Submit whose touch target reaches 44px on a phone, and, once sent, the
// record's Submitted as a quiet word in the same box.
for (const [device, viewport, mobile] of SIZES) {
  test(`the block's chips, lift and compact Submit, and the record's quiet Submitted (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
      await page.goto(`${shell.origin}/shell/?chat=asks&delay=150&several=1`)
      await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
      // The shell's base stylesheet, which defines the button's touch reach,
      // comes with main.jsx, which this page skips.
      await page.addStyleTag({ url: '/src/index.css?direct' })
      await settled(page)
      const drawn = await page.evaluate(() => {
        const block = document.querySelector('.owner-requests-row .qcard.owner-requests')
        const style = getComputedStyle(block)
        const marks = id => [...document.querySelectorAll(`.owner-requests-row [data-request-id="${id}"] .qcard__mark--num`)]
          .map(mark => getComputedStyle(mark).borderRadius)
        const submit = document.querySelector('.owner-requests-row .qcard__submit')
        const reach = getComputedStyle(submit, '::after')
        return {
          edge: style.borderTopColor, page: getComputedStyle(document.body).backgroundColor, shadow: style.boxShadow,
          one: marks('r-tone'), approval: marks('r-publish'), several: marks('r-areas'),
          hint: document.querySelector('.owner-requests-row [data-request-id="r-areas"] .owner-requests__hint')?.textContent,
          minHeight: getComputedStyle(submit).minHeight, afterTop: reach.content === 'none' ? null : reach.top,
          dense: document.documentElement.classList.contains('mobius-desktop-density') && matchMedia('(min-width: 1024px)').matches,
        }
      })
      assert.notEqual(drawn.edge, drawn.page, 'an edge apart from the page')
      assert.notEqual(drawn.shadow, 'none', 'a soft shadow below')
      assert.ok(drawn.one.length === 3 && drawn.one.every(radius => radius === '50%'), `round chips for one choice: ${drawn.one}`)
      assert.ok(drawn.approval.every(radius => radius === '50%'), 'an approval is one choice')
      assert.ok(drawn.several.length === 4 && drawn.several.every(radius => radius === '5px'), `square chips for several: ${drawn.several}`)
      assert.equal(drawn.hint, 'Select all that apply')
      // 36px, in the shell's whole-pixel desktop density on a desktop.
      assert.equal(drawn.minHeight, `${drawn.dense ? densityRound(36, DESKTOP_DENSITY, { even: true }) : 36}px`, 'Submit is drawn 36px tall')
      assert.equal(drawn.afterTop, mobile ? '-5px' : null, mobile ? 'a 44px touch target on a phone: 34px inside the border, and 5px each side' : 'no touch band for a mouse')

      await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [data-request-id="r-areas"] [role="checkbox"]')]
        .find(option => option.textContent.includes('Sync')).click())
      await settled(page)
      assert.equal(await page.locator('.owner-requests-row [data-request-id="r-areas"] .qcard__mark-tick').count(), 1,
        'a chosen square chip shows a tick')

      const box = await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').getBoundingClientRect().height)
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForSelector('.chat__msg--pending-reply', { timeout: 10000 })
      await settled(page)
      await page.evaluate(() => window.endTurn())
      await page.waitForSelector('.qcard.owner-requests--record .qcard__submit', { timeout: 10000 })
      const record = await page.evaluate(() => {
        const button = document.querySelector('.qcard.owner-requests--record .qcard__submit')
        const style = getComputedStyle(button)
        const areas = document.querySelector('.qcard.owner-requests--record [data-request-id="r-areas"]')
        return { text: button.textContent, background: style.backgroundColor, border: style.borderTopColor,
          height: button.getBoundingClientRect().height,
          marks: [...areas.querySelectorAll('.qcard__mark--num')].map(mark => getComputedStyle(mark).borderRadius),
          hint: areas.querySelector('.owner-requests__hint')?.textContent }
      })
      assert.ok(record.marks.length === 4 && record.marks.every(radius => radius === '5px'), `the record keeps square chips: ${record.marks}`)
      assert.equal(record.hint, 'Select all that apply', 'and the hint, so the entry keeps its height')
      assert.equal(record.text, 'Submitted')
      assert.equal(record.background, 'rgba(0, 0, 0, 0)', 'no button fill')
      assert.equal(record.border, 'rgba(0, 0, 0, 0)', 'no button edge')
      assert.equal(record.height, box, 'the same box, so the record keeps the block’s size')
    } finally {
      await context.close()
    }
  })
}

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
