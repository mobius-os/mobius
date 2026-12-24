// A request a turn's end shows is drawn only where it belongs, and nothing
// moves for a reader scrolled up in the conversation: the real App runs in
// Chromium over an in-page fake backend (ownerBlockScrolledUp.fixture.jsx),
// the reader has scrolled up so the place the block held while the turn ran
// is just above the message box, and every frame is read from the turn's end
// until well after its done. The server shows the requests (its
// owner_requests_changed event) before it saves the reply and says done; the
// fixture leaves 600ms between them, so that window spans many frames.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockScrolledUp.fixture.jsx', 'the mounted scrolled-up block test')
const { skip } = shell

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]
const TRANSCRIPT = '[...document.querySelectorAll(".chat__scroll")].find(node => node.querySelector(".chat__list > li"))'

async function open(browserContext, query) {
  const page = await browserContext.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${shell.origin}/shell/?chat=long${query}`)
  await page.waitForFunction(`${TRANSCRIPT}?.querySelector('[data-key="a11"]')`, null, { timeout: 60000 })
  await settled(page)
  return page
}

// The turn writes on, then the reader scrolls up with real wheels until the
// row `key` ends just above the message box.
async function scrollUpTo(page, key) {
  await page.evaluate(() => window.turn.text('More of the summary follows here, sentence after sentence. '))
  await settled(page)
  const box = await page.evaluate(`(() => { const box = ${TRANSCRIPT}.getBoundingClientRect(); return { x: box.x + box.width / 2, y: box.y + box.height / 2 } })()`)
  await page.mouse.move(box.x, box.y)
  for (let i = 0; i < 8; i += 1) { await page.mouse.wheel(0, -600); await settled(page, 2) }
  await settled(page)
  for (let i = 0; i < 80; i += 1) {
    const gap = await page.evaluate(`(() => {
      const scroller = ${TRANSCRIPT}
      const foot = [...document.querySelectorAll('.chat__foot')].find(node => node.offsetParent)
      return Math.round(foot.getBoundingClientRect().top - scroller.querySelector('[data-key="${key}"]').getBoundingClientRect().bottom)
    })()`)
    if (gap > 60 && gap < 200) break
    await page.mouse.wheel(0, gap > 200 ? -100 : 100)
    await settled(page, 2)
  }
  await settled(page)
  for (let i = 0; i < 2; i += 1) {
    await page.evaluate(() => window.turn.text('Still writing the summary, more words arrive. '))
    await settled(page)
  }
}

// Frames from the turn's end (the new request shown, in the server's order)
// until the page settles after the new request is drawn.
async function endWithNewRequest(page) {
  await page.evaluate(() => window.blockFrames.start())
  await page.evaluate(() => { window.turn.ask('publish'); return window.turn.end() })
  await page.waitForFunction(`${TRANSCRIPT}.querySelector('[data-request-id="r-publish"]')`, null, { timeout: 10000 })
  await settled(page)
  return page.evaluate(() => window.blockFrames.stop())
}

const show = frames => frames.map(frame => `${frame.scrollTop}:${frame.blocks.map(block => `${block.kind}@${block.index}/${block.of}[${block.ids.join(',')}]${block.top},${block.height}${block.inView ? '!' : ''}`).join(';')}`).join(' ')

for (const [device, viewport, mobile] of SIZES) {
  test(`A request shown at the end of the answer's turn is first drawn at the end of its reply, nothing moving in the scrolled-up view (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await open(context, '&idle=1&carried=1')
      await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
      await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [role="radio"]')].find(option => option.textContent.includes('Formal')).click())
      await settled(page)
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForSelector('[data-active-assistant="true"]', { timeout: 10000 })
      await scrollUpTo(page, 'a11')
      const frames = await endWithNewRequest(page)

      assert.deepEqual([...new Set(frames.map(frame => frame.scrollTop))], [frames[0].scrollTop],
        `the reader's scroll position never changes: ${show(frames)}`)
      const answered = frames.map(frame => frame.blocks.find(block => block.ids.includes('r-tone') || block.kind === 'record'))
      assert.ok(answered.every(block => block?.inView), `the answered block stays in view above the message box: ${show(frames)}`)
      assert.deepEqual([...new Set(answered.map(block => `${block.top},${block.height}`))], [`${answered[0].top},${answered[0].height}`],
        `the answered block keeps its place and size in every frame: ${show(frames)}`)
      assert.ok(frames.every(frame => !frame.blocks.some(block => block.ids.includes('r-publish') && block.inView)),
        `the new request is never drawn in the reader's view: ${show(frames)}`)
      assert.ok(frames.every(frame => !frame.blocks.some(block => block.ids.includes('r-publish') && block.ids.includes('r-tone'))),
        `the new request never joins the answered block: ${show(frames)}`)
      const first = frames.find(frame => frame.blocks.some(block => block.ids.includes('r-publish')))
      const drawn = first.blocks.find(block => block.ids.includes('r-publish'))
      const record = first.blocks.find(block => block.kind === 'record')
      assert.ok(record && drawn.index > record.index && drawn.kind === 'live',
        `from its first frame the new request is the live block after the answered record, at the end: ${show([first])}`)
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside) + .chat__reply--foot').count(), 1,
        'the block sits above its reply’s footer')
      const cue = page.getByRole('button', { name: 'Question waiting in chat — tap to view' })
      await cue.waitFor({ state: 'visible', timeout: 10000 })
      await cue.click()
      await page.waitForFunction(`${TRANSCRIPT}?.querySelector('[data-request-id="r-publish"]')?.getBoundingClientRect().top < ${TRANSCRIPT}?.getBoundingClientRect().bottom`,
        null, { timeout: 10000 })
    } finally {
      await context.close()
    }
  })
}

test('A request shown at the end of a turn the owner\'s message started leaves no folded line where the turn began (phone)', { skip }, async () => {
  const [, viewport] = SIZES[0]
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await open(context, '')
    await scrollUpTo(page, 'u-run')
    const frames = await endWithNewRequest(page)
    assert.deepEqual([...new Set(frames.map(frame => frame.scrollTop))], [frames[0].scrollTop],
      `the reader's scroll position never changes: ${show(frames)}`)
    assert.ok(frames.every(frame => frame.blocks.every(block => block.kind === 'live' && !block.inView)),
      `only the live block is ever drawn, and never in the reader's view: ${show(frames)}`)
    const last = frames.at(-1)
    assert.equal(last.blocks.length, 1, `one block: ${show([last])}`)
    assert.ok(last.blocks[0].index > last.keys.split('|').indexOf('u-run'), `after the turn's reply: ${last.keys}`)
  } finally {
    await context.close()
  }
})

test('A chat opened while a turn runs draws the line of a request folded aside where the turn began, not before every row (phone)', { skip }, async () => {
  const [, viewport] = SIZES[0]
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await open(context, '&carried=1')
    await page.waitForSelector('.owner-requests-row--aside', { timeout: 10000 })
    const order = await page.evaluate(`(() => {
      const scroller = ${TRANSCRIPT}
      const line = scroller.querySelector('.owner-requests-row--aside')
      const follows = (a, b) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
      return { afterReply: follows(scroller.querySelector('[data-key="a11"]'), line), beforeMessage: follows(line, scroller.querySelector('[data-key="u-run"]')) }
    })()`)
    assert.deepEqual(order, { afterReply: true, beforeMessage: true },
      'the line sits where the conversation ended before the turn: after the last reply, before the owner’s message')
  } finally {
    await context.close()
  }
})

async function sendToTail(page, editor, scroller) {
  await editor.fill('Please keep the summary short and use plain language. '.repeat(11))
  await settled(page)
  await scroller.evaluate(s => {
    s.dispatchEvent(new WheelEvent('wheel', { deltaY: 2000, bubbles: true }))
    s.scrollTop = s.scrollHeight
  })
  await settled(page)
  await page.locator('.chat__send:visible').tap()
  await page.waitForFunction(() => document.body.textContent.includes('Here is the summary section.'))
}

test('drafting keeps a reserved prompt pinned but lifts a full reply with the keyboard', { skip }, async () => {
  const width = 426
  const context = await shell.browser.newContext({ viewport: { width, height: 860 }, isMobile: true, hasTouch: true })
  try {
    const page = await open(context, '&idle=1')
    const editor = page.locator('.chat__editor-content:visible')
    const scroller = page.locator('.chat__scroll:visible')
    const measure = async () => {
      await settled(page)
      return scroller.evaluate(s => {
        const last = [...s.querySelectorAll('.chat__msg--user')].at(-1)
        return {
          mode: s.dataset.scrollMode,
          top: last.getBoundingClientRect().top - s.getBoundingClientRect().top,
          gap: s.scrollHeight - s.scrollTop - s.clientHeight,
          room: s.querySelector('.spacer-dynamic').offsetHeight,
        }
      })
    }
    await sendToTail(page, editor, scroller)
    await editor.blur()
    const pinned = await measure()
    assert.equal(pinned.mode, 'PIN_USER_MSG')
    assert.ok(pinned.room > 1 && pinned.room < 326, 'the reply fits only with the keyboard closed')
    await editor.tap()
    assert.equal((await measure()).mode, 'PIN_USER_MSG')
    await editor.fill('One more thing')
    for (const height of [654, 534, 860]) {
      await page.setViewportSize({ width, height })
      const current = await measure()
      assert.equal(current.mode, 'PIN_USER_MSG')
      assert.ok(Math.abs(current.top - pinned.top) <= 1)
    }

    await page.evaluate(() => window.turn.text('More of the report follows here. '.repeat(80)))
    await page.waitForSelector('.chat__scroll[data-scroll-mode="FOLLOW_BOTTOM"]')
    const full = await measure()
    await editor.blur()
    await editor.tap()
    await page.setViewportSize({ width, height: 534 })
    const lifted = await measure()
    assert.ok(Math.abs(lifted.gap) <= 2)
    assert.ok(Math.abs(full.top - lifted.top - 326) <= 2)
    await page.setViewportSize({ width, height: 860 })
    assert.ok(Math.abs((await measure()).top - full.top) <= 2)
  } finally { await context.close() }
})

for (const moved of [false, true]) {
  test(`follow-up Send with the keyboard open ${moved ? 'preserves reader scroll' : 'pins the new prompt'}`, { skip }, async () => {
    const width = 426
    const context = await shell.browser.newContext({ viewport: { width, height: 860 }, isMobile: true, hasTouch: true })
    try {
      const page = await open(context, '&idle=1')
      const editor = page.locator('.chat__editor-content:visible')
      const scroller = page.locator('.chat__scroll:visible')
      const send = page.locator('.chat__send:visible')
      await sendToTail(page, editor, scroller)
      await page.evaluate(() => window.turn.end())
      await page.locator('.chat__stop:visible').waitFor({ state: 'hidden' })
      await editor.blur()
      await settled(page)
      await editor.tap()
      await page.setViewportSize({ width, height: 534 })
      await editor.fill('One more thing')
      await settled(page)
      assert.equal(await scroller.getAttribute('data-scroll-mode'), 'PIN_USER_MSG')
      if (moved) {
        await scroller.evaluate(s => {
          s.dispatchEvent(new WheelEvent('wheel', { deltaY: -120, bubbles: true }))
          s.scrollTop -= 120
        })
        await settled(page)
      }
      const before = await scroller.evaluate(s => s.scrollTop)
      await send.tap()
      await scroller.locator('.chat__msg--user').filter({ hasText: 'One more thing' }).waitFor()
      await settled(page)
      const after = await scroller.evaluate(s => ({
        mode: s.dataset.scrollMode, top: s.scrollTop,
        pin: [...s.querySelectorAll('.chat__msg--user')].at(-1).offsetTop - s.scrollTop,
      }))
      if (moved) assert.ok(Math.abs(after.top - before) <= 1, JSON.stringify(after))
      else {
        assert.equal(after.mode, 'PIN_USER_MSG')
        assert.ok(Math.abs(after.pin - 4) <= 1, JSON.stringify(after))
      }
    } finally { await context.close() }
  })
}
