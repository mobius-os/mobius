// The submitted answers through the turn that follows (see ownerBlockSubmit.test.js):
// a Submit straight from a focused entry, a closing message as first text, one
// answered entry, the turn's end, a saved correction, a scrolled-up reader, and
// the block as drawn. The real App runs in Chromium over ownerBlockSubmit.fixture.jsx.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { DESKTOP_DENSITY, densityRound } from '../../../lib/desktopDensity.js'
import { mountedShell, settled, shot } from './ownerMountHarness.js'
import { SIZES, OWNER_SIZES, submitPages, pressFrame, stillFrom, describeFrames, replyInView } from './ownerBlockSubmitPage.js'

const shell = await mountedShell(() => 'ownerBlockSubmit.fixture.jsx', 'the mounted block-submit turn test')
const { skip } = shell
const openAndAnswer = submitPages(shell)

// The most common sequence: the owner types the last answer and presses
// Submit straight from that entry, with no blur and no scroll first. A reader
// at the bottom follows the reply, as after a send; what is open steps aside.
for (const [device, viewport, mobile] of OWNER_SIZES) {
  test(`Submit straight from a focused entry at the bottom follows the reply (${device})`, { skip }, async () => {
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
      const pressAt = pressFrame(frames)
      const textAt = frames.findIndex(frame => frame.text)
      assert.ok(pressAt > 0 && textAt > pressAt, `press, then text: ${pressAt} ${textAt}`)
      assert.ok(frames.slice(pressAt, textAt).some(frame => frame.thinking), 'Thinking came between')
      assert.ok(frames.every((frame, i) => !i || frame.scrollTop >= frames[i - 1].scrollTop), `the view never scrolls back: ${describeFrames(frames)}`)
      assert.ok(frames.every(frame => !frame.arrow), `no jump-to-latest arrow appears: ${describeFrames(frames)}`)
      assert.ok(frames.every((frame, i) => frame.toneVisible === i < pressAt), 'the question still open steps aside from the press')
      assert.equal(frames.at(-1).mode, 'FOLLOW_BOTTOM', 'the reader keeps following the reply')
      assert.ok(await replyInView(page), 'whose latest words are in view')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of OWNER_SIZES) {
  test(`a question closing message as first text changes nothing about the answers' record (${device})`, { skip }, async () => {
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
      const pressAt = pressFrame(frames)
      const textAt = frames.findIndex(frame => frame.questionMessageText)
      assert.ok(pressAt > 0 && textAt > pressAt)
      assert.ok(frames.slice(pressAt, textAt).some(frame => frame.thinking), 'Thinking came between')
      for (const key of ['answeredDocTop', 'titleDocTop', 'cardHeight']) stillFrom(frames, key, pressAt)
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
      assert.ok(beforeText.every(frame => frame.marks.length === 0), 'no mark of an ask appears before first text')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a partial answer stays in place and the reply never disappears across the turn end (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@1200', { every: false, follow: true })
      await shot(page, `plain-before-${device}.png`)
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      // Until the follow-bottom controller settles after the reply's first text.
      await settled(page)
      const firstVisible = await page.evaluate(() => window.blockFrames.frames.findIndex(frame => frame.replyTextVisible))
      const endAt = await page.evaluate(() => window.blockFrames.frames.length)
      const compactBefore = await page.evaluate(() => window.compactReads)
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(before => window.compactReads > before, compactBefore, { timeout: 10000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      await shot(page, `plain-end-${device}.png`)
      assert.ok(frames.slice(firstVisible).every(frame => frame.replyTextVisible), 'the painted reply never disappears at turn end')
      const returned = frames.slice(endAt).findIndex(frame => frame.toneVisible)
      assert.ok(returned >= 0 && frames.slice(firstVisible, endAt).every(frame => !frame.toneVisible), 'the question still open comes back only as the turn ends')
      assert.ok(frames.slice(endAt + returned).every(frame => frame.openBlockAfterReply), 'below the reply, and stays')
      assert.ok(frames.every((frame, i) => !i || frame.scrollTop >= frames[i - 1].scrollTop), `the view only scrolls down: ${describeFrames(frames)}`)
      assert.ok(frames.every(frame => Math.abs(frame.answeredDocTop - frames[0].answeredDocTop) <= 2), 'the answered entry keeps its place in the chat')
      assert.ok(frames.filter(frame => frame.afterCardGap != null).every(frame => frame.afterCardGap <= 32), 'with no blank row held below it')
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
        .every(frame => frame.afterCardGap <= 32), 'what follows the answered card is directly below it')
    } finally { await context.close() }
  })
}

// What the owner reads stays put from Submit on, whatever comes and goes
// around it: the waiting row leaving the foot as the turn starts, the reply
// growing below the answer and the turn's end.
for (const position of ['bottom', 'above the bottom']) {
  test(`answering one of several questions with a Goal and a wait shown moves nothing on screen, read from ${position} (phone)`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport: SIZES[0][1], deviceScaleFactor: 1, isMobile: true, hasTouch: true })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=thinking@300,text@1000&goal=1&waits=1&work=1', { every: false, follow: true, requireScroll: false })
      if (position !== 'bottom') {
        await page.mouse.wheel(0, -120)
        await settled(page)
      }
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      await settled(page)
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(() => !document.querySelector('.chat__stop'), null, { timeout: 10000 })
      await settled(page)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      stillFrom(frames, 'publishTop', 0)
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
