// Submitting the block of open requests moves nothing: the real App runs in
// Chromium over an in-page fake backend (ownerBlockSubmit.fixture.jsx), the
// chat sits at its bottom with the block just above the asking reply's footer,
// and the block's top is read every frame from the press until the turn's
// Thinking row has been on screen for a while, at phone and desktop sizes,
// with every entry answered and with only one. The started turn's own reads
// answer 300ms late, so the time between the answer's response and the
// Thinking row spans many frames.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants, mkdir } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { DESKTOP_DENSITY, densityRound } from '../../../lib/desktopDensity.js'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/ownerBlockSubmit.fixture.jsx'
let vite, http, browser, viteCache, origin

// As the mounted Shell test: CI installs Playwright's Chromium and must run
// this; elsewhere CHROME_BIN or an installed Playwright Chromium is used, and
// without one the test is skipped (not failed).
async function findChromium() {
  let chromium
  try { ({ chromium } = await import('@playwright/test')) } catch { return null }
  const executablePath = process.env.CHROME_BIN || chromium.executablePath()
  try { await access(executablePath, constants.X_OK) } catch {
    if (process.env.CHROME_BIN) throw Error(`CHROME_BIN is not an executable Chromium path: ${process.env.CHROME_BIN}`)
    return null
  }
  return { chromium, executablePath }
}
const found = await findChromium()
if (!found && process.env.CI) throw Error('Mounted ChatView tests require Playwright Chromium in CI.')
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted block-submit test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'owner-block-submit-vite-'))
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'), configLoader: 'runner',
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  http = createHttpServer(async (req, res) => {
    if (req.url.startsWith('/shell/')) {
      res.writeHead(200, { 'Content-Type': 'text/html' })
      res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="${FIXTURE}"></script></body></html>`))
    } else vite.middlewares(req, res)
  })
  await new Promise(resolve => http.listen(0, '127.0.0.1', resolve))
  origin = `http://127.0.0.1:${http.address().port}`
  browser = await found.chromium.launch({
    executablePath: found.executablePath,
    args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'],
  })
})

after(async () => {
  await browser?.close()
  http?.closeAllConnections?.()
  if (http) await new Promise(resolve => http.close(resolve))
  if (vite) await vite.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

// Open the chat at its bottom and answer the block (every entry, or only the
// approval). `follow` first scrolls up and back down, so the reader follows
// the bottom as one who read the question there does.
async function openAndAnswer(page, query, { every, follow = false, requireScroll = true }) {
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?chat=asks&${query}`)
  await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
  // The open settles (scroll restoration, the stream-open reconcile).
  if (requireScroll) await page.waitForFunction(() => {
    const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
    return scroller && scroller.scrollHeight > scroller.clientHeight
      && Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
  }, null, { timeout: 60000 })
  await page.waitForTimeout(1500)
  if (!requireScroll) await page.evaluate(() => {
    const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
    if (scroller) scroller.scrollTop = scroller.scrollHeight
  })
  if (follow) {
    const box = await page.locator('.chat__scroll:has(.owner-requests-row)').boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + 200)
    await page.mouse.wheel(0, -300)
    await page.waitForTimeout(400)
    await page.mouse.wheel(0, 3000)
    await page.waitForTimeout(800)
  }
  const choose = label => page.evaluate(text => [...document.querySelectorAll('.owner-requests-row [role="radio"]')]
    .find(option => option.textContent.includes(text)).click(), label)
  await choose('Publish')
  if (every) {
    await choose('Plain and friendly')
    await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
    await page.evaluate(() => document.activeElement?.blur())
  }
  await page.waitForTimeout(300)
  const atBottom = await page.evaluate(() => {
    const scroller = document.querySelector('.owner-requests-row').closest('.chat__scroll')
    return Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
  })
  assert.ok(atBottom, 'the chat is at its bottom, the asking reply’s footer below the block')
  assert.ok(await page.locator('.owner-requests-row + .chat__reply--foot').count(), 'the footer follows the block')
}

const describeFrames = frames => frames.map(frame => `${frame.top}${frame.footer ? 'F' : ''}${frame.thinking ? 'T' : ''}${frame.text ? 'X' : ''}`).join(' ')

const shot = async (page, name) => {
  if (!process.env.QA_SHOTS_DIR) return
  await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
  await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, name) })
}

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]

for (const [device, viewport, mobile] of SIZES) {
  for (const answered of ['every entry', 'one entry']) {
    test(`Submit at the bottom of the chat moves nothing until the turn's Thinking row is drawn (${device}, ${answered} answered)`, { skip }, async () => {
      const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
      try {
        const page = await context.newPage()
        await openAndAnswer(page, 'delay=150&start=300', { every: answered === 'every entry' })

        if (answered === 'one entry') await shot(page, `partial-before-${device}.png`)
        await page.evaluate(() => window.blockFrames.start())
        // A DOM click: a pointer click could scroll the button into view first.
        await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
        await page.waitForSelector('.chat__msg--pending-reply', { timeout: 10000 })
        if (answered === 'one entry') await shot(page, `partial-thinking-${device}.png`)
        await page.waitForTimeout(500)
        const frames = await page.evaluate(() => window.blockFrames.stop())

        const thinkingAt = frames.findIndex(frame => frame.thinking)
        assert.ok(thinkingAt > 0, 'the Thinking row arrives after the press')
        const tops = [...new Set(frames.map(frame => frame.top))]
        assert.deepEqual(tops, [frames[0].top],
          `the block's top never changes (${frames.length} frames, Thinking from frame ${thinkingAt}): ${describeFrames(frames)}`)
        if (answered === 'one entry') {
          const beforeText = frames.filter(frame => !frame.text && frame.submitTop !== null)
          assert.deepEqual([...new Set(beforeText.map(frame => frame.submitTop))], [frames[0].submitTop],
            'the quiet Submitted button stays in its original footer slot before first reply text')
        }
        assert.ok(frames.every(frame => frame.footer || frame.thinking),
          'the footer’s line is held until the Thinking row takes its place in the same frame')
      } finally {
        await context.close()
      }
    })
  }
}

test('older question marks keep their slots through partial Submit and Thinking (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'oldMark=1&delay=150&start=300&script=text@500', { every: false })
    assert.equal(await page.locator('.owner-requests-row--aside').count(), 1)
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.streamText), null, { timeout: 60000 })
    const frames = await page.evaluate(() => window.blockFrames.stop())
    const protectedFrames = frames.filter(frame => !frame.textSent)
    assert.ok(protectedFrames.some(frame => frame.thinking), describeFrames(frames))
    assert.ok(protectedFrames.every(frame => frame.marks.length === 1), 'the prior mark never disappears')
    assert.ok(frames.every(frame => frame.oldMark), 'the prior prompt mark survives through first text')
    for (const key of ['top', 'submitTop', 'scrollTop']) {
      assert.deepEqual([...new Set(protectedFrames.map(frame => frame[key]))], [frames[0][key]], `${key} stays still before first text`)
    }
    assert.ok((await page.locator('.owner-requests-row--aside').allTextContents()).some(text => text.includes('Who is the audience?')),
      'first text still retains the saved prompt mark')
  } finally { await context.close() }
})

test('an older mark at the same asking reply keeps its slot when a new mark appears (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'oldMarkSame=1&delay=150&start=300&script=text@1200', { every: false })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
    const frames = await page.evaluate(() => window.blockFrames.stop())
    assert.ok(frames.every(frame => frame.oldMark), 'the older mark never disappears')
    assert.deepEqual([...new Set(frames.map(frame => frame.marks[0]))], [frames[0].marks[0]],
      'the older mark retains its historical slot')
    assert.deepEqual([...new Set(frames.map(frame => frame.publishTop))], [frames[0].publishTop],
      'the answered entry stays put while the new same-origin mark appears after it')
    assert.equal(frames.at(-1).marks.length, 2, 'one old and one new mark, not a duplicate')
  } finally { await context.close() }
})

for (const [device, viewport, mobile] of SIZES) {
  test(`partial Submit during blur grace hides the other question without moving the block (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await page.addInitScript(() => localStorage.setItem('qa-draft:asks:owner-requests', JSON.stringify({ version: 1,
        drafts: { 'r-tone': { revision: 0, selected: [], text: 'Keep this tone note' } }, files: [] })))
      await openAndAnswer(page, 'delay=150&start=300&script=text@500', { every: false })
      const textarea = page.locator('.owner-requests-row [data-request-id="r-title"] textarea')
      await textarea.fill('Spring release')
      await textarea.evaluate(el => el.blur())
      assert.match(await page.locator('.owner-requests-row .qcard__submit').textContent(), /2 of 3/)
      await shot(page, `r9-before-${device}.png`)
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      await page.mouse.click(button.x + button.width / 2, button.y + button.height / 2)
      await page.waitForSelector('.chat__msg--pending-reply', { timeout: 10000 })
      assert.equal(await page.locator('.owner-requests-row [data-request-id="r-tone"]:visible').count(), 0,
        'the unanswered entry hides despite blur grace')
      await shot(page, `r9-thinking-${device}.png`)
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
      const frames = await page.evaluate(() => window.blockFrames.frames)
      const firstTextAt = frames.findIndex(frame => frame.text)
      assert.ok(firstTextAt > 0, 'the first reply text appeared in the DOM after Submit')
      assert.equal(frames[firstTextAt].heldCard, false, 'the card itself releases its height in the first text frame')
      const beforeText = frames.slice(0, firstTextAt)
      assert.ok(beforeText.some(frame => frame.thinking), 'the block persists through Thinking')
      for (const key of ['top', 'publishTop', 'titleTop', 'submitTop', 'scrollTop']) {
        assert.deepEqual([...new Set(beforeText.map(frame => frame[key]))], [frames[0][key]], `${key} stays fixed through first text`)
      }
      assert.ok(beforeText.some(frame => frame.sent), 'acknowledgement is sampled before first text')
      assert.ok(beforeText.filter(frame => frame.sent).every(frame => !frame.toneVisible), 'no unanswered entry after acknowledgement')
      assert.ok(beforeText.every(frame => !frame.toneMark), 'the new trace waits for first visible reply text')
      assert.equal(await page.locator('.owner-requests-row [data-request-id="r-tone"]:visible').count(), 0,
        'unanswered entry stays hidden after first text')
      await shot(page, `r9-text-${device}.png`)
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row [data-request-id="r-tone"]'))
      await page.waitForTimeout(250)
      const throughEnd = await page.evaluate(() => window.blockFrames.stop())
      const titleAtText = throughEnd[firstTextAt].titleDocTop
      assert.ok(titleAtText < throughEnd[0].titleDocTop, 'the lower answered entry compacts upward once, in the first text frame')
      assert.ok(throughEnd.slice(firstTextAt).filter(frame => frame.titleDocTop != null)
        .every(frame => Math.abs(frame.titleDocTop - titleAtText) <= 2),
      'after the first-text compaction, the lower answered entry keeps one document position through turn end')
      assert.equal(await page.locator('.owner-requests-row [data-request-id="r-tone"]:visible').count(), 1)
      assert.equal(await page.locator('.owner-requests-row [data-request-id="r-tone"] textarea').inputValue(), 'Keep this tone note')
      await shot(page, `r9-end-${device}.png`)
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a same-origin unanswered question gains one trace when its reserved slot ends (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@500', { every: false })
      await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
      await page.evaluate(() => document.activeElement?.blur())
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      await page.mouse.click(button.x + button.width / 2, button.y + button.height / 2)
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.text), null, { timeout: 60000 })
      const frames = await page.evaluate(() => window.blockFrames.stop())
      assert.ok(frames.filter(frame => !frame.text).every(frame => !frame.toneMark),
        'the hidden entry reserves its slot instead of inserting a trace before first text')
      await page.waitForFunction(() => [...document.querySelectorAll('.owner-requests-row--aside')]
        .some(node => node.textContent.includes('How formal should the release notes read?')))
      assert.equal(await page.locator('.owner-requests-row--aside').count(), 1, 'one saved-origin trace replaces the hidden slot')
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row [data-request-id="r-tone"]'))
      assert.equal(await page.locator('.owner-requests-row--aside').count(), 1,
        'the live entry returns after the new reply while its single asking-origin mark remains')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`one answered entry keeps its card and Submitted footer through the first DOM text (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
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
  test(`a question closing message releases every reservation in its first visible text frame (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=question@1800', { every: false })
      await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
      await page.evaluate(() => document.activeElement?.blur())
      await page.evaluate(() => window.blockFrames.start())
      const button = await page.locator('.owner-requests-row .qcard__submit').boundingBox()
      await page.mouse.click(button.x + button.width / 2, button.y + button.height / 2)
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.questionMessageText), null, { timeout: 60000 })
      const frames = await page.evaluate(() => window.blockFrames.stop())
      const firstTextAt = frames.findIndex(frame => frame.questionMessageText)
      assert.ok(firstTextAt > 0)
      const beforeText = frames.slice(0, firstTextAt)
      assert.ok(beforeText.some(frame => frame.thinking), 'the answer stayed reserved during Thinking')
      for (const key of ['top', 'publishTop', 'titleTop', 'submitTop', 'scrollTop']) {
        assert.deepEqual([...new Set(beforeText.map(frame => frame[key]))], [frames[0][key]],
          `${key} stays fixed in every frame before closing-message prose appears`)
      }
      assert.ok(beforeText.every(frame => !frame.toneMark), 'the same-origin mark waits for the text commit')
      assert.equal(await page.locator('[data-request-slot]').count(), 0, 'the hidden entry slot ends with visible prose')
      assert.equal(await page.locator('.owner-requests--held').count(), 0, 'the card footprint ends with visible prose')
      assert.ok((await page.locator('.owner-requests-row--aside').allTextContents())
        .some(text => text.includes('How formal should the release notes read?')),
      'the hidden question gains its one mark in the text commit')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`partial answer remains in place and the reply never disappears across delayed persistence (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@1200&persistDelay=1000', { every: false, follow: true })
      await shot(page, `plain-before-${device}.png`)
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      // Long enough for the follow-bottom controller to settle after the
      // reply's first text: a floor taller than the list's content showed up
      // as a scroll step about 0.3 s later.
      await page.waitForTimeout(800)
      // First text is the first DOM text (the stream reveals it a character
      // per frame); the full phrase only marks the reply as painted.
      const firstText = await page.evaluate(() => window.blockFrames.frames.findIndex(frame => frame.text))
      const firstVisible = await page.evaluate(() => window.blockFrames.frames.findIndex(frame => frame.replyTextVisible))
      const endAt = await page.evaluate(() => window.blockFrames.frames.length)
      const compactBefore = await page.evaluate(() => window.compactReads)
      const staleBefore = await page.evaluate(() => window.staleCompactReads)
      await page.evaluate(() => window.endTurn())
      await page.waitForTimeout(2000)
      await page.waitForTimeout(30500)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      await shot(page, `plain-end-${device}.png`)
      // From Submit until the turn ends, this reply is shorter than the room
      // its hidden entries released, so nothing on screen moves.
      const answerFrames = frames.slice(0, endAt)
      assert.ok(firstText > 0 && answerFrames.length > firstText + 1)
      assert.ok(frames.slice(firstVisible).every(frame => frame.replyTextVisible), 'the painted reply never disappears at turn end')
      assert.deepEqual([...new Set(answerFrames.slice(firstText).map(frame => frame.scrollTop))], [frames[firstText].scrollTop],
        `following the bottom, the view does not scroll after first text: ${JSON.stringify(answerFrames.slice(firstText).filter((f, i, all) => i && f.scrollTop !== all[i - 1].scrollTop).slice(0, 3).map(f => ({ t: f.t, scrollTop: f.scrollTop, scrollHeight: f.scrollHeight, publishTop: f.publishTop })))}`)
      // The partial answer's list floor ends in the commit that places the
      // reopened block: releasing it a commit earlier let the browser clamp
      // the scroll position, a one-frame step the wrong way.
      const endFrames = frames.slice(endAt)
      const back = endFrames.findIndex((frame, i) => i > 0 && frame.scrollTop < endFrames[i - 1].scrollTop)
      assert.equal(back, -1, `following the bottom, turn end only scrolls down: ${JSON.stringify(endFrames.slice(Math.max(0, back - 1), back + 2).map(f => ({ t: f.t, scrollTop: f.scrollTop, scrollHeight: f.scrollHeight, tail: f.tail })))}`)
      assert.ok(await page.evaluate(before => window.compactReads > before, compactBefore), 'a compact transcript refetch arrived after the stream ended')
      assert.ok(await page.evaluate(before => window.staleCompactReads > before, staleBefore), 'the compact read arrived before the saved reply')
      const idleFrames = frames.slice(endAt).filter(frame => frame.toneVisible)
      assert.ok(idleFrames.length, 'the remaining question reopens after the newly finished reply')
      assert.ok(idleFrames.every(frame => frame.openBlockAfterReply),
        `every frame that reopens the block places it after the finished reply, including past 30 seconds: ${JSON.stringify(idleFrames.filter(f => !f.openBlockAfterReply).slice(0,5).map(f => ({t:f.t,tail:f.tail,replyTextVisible:f.replyTextVisible,thinking:f.thinking,scrollTop:f.scrollTop})))}`)
      assert.deepEqual([...new Set(answerFrames.map(frame => frame.publishTop))], [frames[0].publishTop],
        `the answered entry keeps its position from Submit until the turn ends, even when following the bottom: ${JSON.stringify([answerFrames[0],answerFrames[firstText-2],answerFrames[firstText-1],answerFrames[firstText]].map(f=>({top:f.top,publishTop:f.publishTop,scrollTop:f.scrollTop,scrollHeight:f.scrollHeight,tail:f.tail,marks:f.marks,footer:f.footer,thinking:f.thinking,mode:f.mode,text:f.text,streamText:f.streamText,replyTextVisible:f.replyTextVisible})))}`)
      assert.ok(frames.filter(frame => frame.answeredDocTop != null)
        .every(frame => Math.abs(frame.answeredDocTop - frames[0].answeredDocTop) <= 2),
      'the answered entry remains at one document coordinate through turn end; only follow scrolling moves it on screen')
      assert.ok(frames.slice(firstText).filter(frame => frame.toneMark)
        .every(frame => frame.toneMarkAfterAnswer),
      'the same-origin mark stays after the answered card from its first frame through turn end')
      assert.ok(frames.slice(firstText).filter(frame => !frame.toneVisible && frame.afterCardGap != null)
        .every(frame => frame.afterCardGap <= 32),
      'after first text the trace/reply follows the compact answered card, with no blank held row')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a same-id stale partial refetch cannot replace finished prose (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@700&persistDelay=1000&stalePartial=1', { every: false, follow: true })
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      const textAt = await page.evaluate(() => window.blockFrames.frames.findIndex(frame => frame.replyTextVisible))
      const before = await page.evaluate(() => window.partialCompactReads)
      await page.evaluate(() => window.endTurn())
      await page.waitForFunction(value => window.partialCompactReads > value, before, { timeout: 10000 })
      await page.waitForTimeout(1400)
      const frames = await page.evaluate(() => window.blockFrames.stop())
      assert.ok(frames.slice(textAt).every(frame => frame.replyTextVisible), 'the terminal prose stays painted through a same-id stale partial')
      assert.ok(frames.filter(frame => frame.answeredDocTop != null)
        .every(frame => Math.abs(frame.answeredDocTop - frames[0].answeredDocTop) <= 2), 'the answer keeps its document coordinate')
      assert.ok(frames.slice(textAt).filter(frame => !frame.toneVisible && frame.afterCardGap != null)
        .every(frame => frame.afterCardGap <= 32), 'no blank region separates the compact card from trace and reply')
    } finally { await context.close() }
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a terminal saved correction replaces the streamed wording (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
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
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      await openAndAnswer(page, 'delay=150&start=300&script=text@700', { every: false })
      await page.evaluate(() => {
        const scroller = document.querySelector('.owner-requests-row').closest('.chat__scroll')
        scroller.scrollTop -= 120
        scroller.dispatchEvent(new Event('scroll'))
      })
      await page.waitForTimeout(200)
      await page.evaluate(() => window.blockFrames.start())
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForFunction(() => window.blockFrames.frames.some(frame => frame.replyTextVisible), null, { timeout: 60000 })
      await page.waitForTimeout(300)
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
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
      await page.goto(`${origin}/shell/?chat=asks&delay=150&several=1`)
      await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
      await page.waitForTimeout(1000)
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
      assert.equal(drawn.afterTop, mobile ? '-4px' : null, mobile ? 'a 44px touch target on a phone' : 'no touch band for a mouse')

      await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [data-request-id="r-areas"] [role="checkbox"]')]
        .find(option => option.textContent.includes('Sync')).click())
      await page.waitForTimeout(200)
      assert.equal(await page.locator('.owner-requests-row [data-request-id="r-areas"] .qcard__mark-tick').count(), 1,
        'a chosen square chip shows a tick')

      const box = await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').getBoundingClientRect().height)
      await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
      await page.waitForSelector('.chat__msg--pending-reply', { timeout: 10000 })
      await page.waitForTimeout(300)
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
      test(`Following the bottom, the block does not move from Submit until the turn's first text (${device}, ${answered} answered, ${start})`, { skip }, async () => {
        const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
        try {
          const page = await context.newPage()
          await openAndAnswer(page, `delay=150&${query}`, { every: answered === 'every entry', follow: true })
          await page.evaluate(() => window.blockFrames.start())
          await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
          await page.waitForSelector(':is(.owner-requests-row, .owner-requests-record) ~ .chat__reply .chat__text', { timeout: 15000 })
          if (answered === 'one entry' && start === 'fast start') await shot(page, `partial-text-${device}.png`)
          await page.waitForTimeout(1200)
          const frames = await page.evaluate(() => window.blockFrames.stop())

          const textAt = frames.findIndex(frame => frame.text)
          const thinkingAt = frames.findIndex(frame => frame.thinking)
          assert.ok(thinkingAt > 0 && textAt > thinkingAt, `Thinking, then text: ${describeFrames(frames)}`)
          assert.ok(frames.slice(thinkingAt, textAt).some(frame => !frame.thinking && !frame.footer),
            'the turn’s first activity replaced its Thinking row before the text')
          const before = frames.slice(0, textAt)
          assert.deepEqual([...new Set(before.map(frame => frame.top))], [frames[0].top],
            `the block's top never changes before the text (${frames.length} frames, Thinking from ${thinkingAt}, text from ${textAt}): ${describeFrames(frames)}`)
          assert.equal(frames.at(-1).mode, 'FOLLOW_BOTTOM', 'the reader follows the bottom throughout')
          assert.ok(frames.at(-1).text, 'the continuing reply is visible after the protected interval')
        } finally {
          await context.close()
        }
      })
    }
  }
}

test('A first line taller than the slot grows downward by exactly its excess (phone)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[0][1], deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    await openAndAnswer(page, 'delay=150&start=0&script=longtool@300', { every: true, follow: true })
    await page.evaluate(() => window.blockFrames.start())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForSelector('.chat__reply--opening', { timeout: 15000 })
    await page.waitForTimeout(1500)
    const frames = await page.evaluate(() => window.blockFrames.stop())
    const { slot, row } = await page.evaluate(() => {
      const opening = document.querySelector('.owner-requests-row + .chat__reply--opening')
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
