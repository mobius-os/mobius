// A request a turn's end shows is drawn only where it belongs, and nothing
// moves for a reader scrolled up in the conversation: the real App runs in
// Chromium over an in-page fake backend (ownerBlockScrolledUp.fixture.jsx),
// the reader has scrolled up so the place the block held while the turn ran
// is just above the message box, and every frame is read from the turn's end
// until well after its done. The server shows the requests (its
// owner_requests_changed event) before it saves the reply and says done; the
// fixture leaves 600ms between them, so that window spans many frames.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/ownerBlockScrolledUp.fixture.jsx'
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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted scrolled-up block test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'owner-block-scrolled-up-vite-'))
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

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]
const TRANSCRIPT = '[...document.querySelectorAll(".chat__scroll")].find(node => node.querySelector(".chat__list > li"))'

async function open(browserContext, query) {
  const page = await browserContext.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?chat=long${query}`)
  await page.waitForFunction(`${TRANSCRIPT}?.querySelector('[data-key="a11"]')`, null, { timeout: 60000 })
  await page.waitForTimeout(1500)
  return page
}

// The turn writes on, then the reader scrolls up with real wheels until the
// row `key` ends just above the message box.
async function scrollUpTo(page, key) {
  await page.evaluate(() => window.turn.text('More of the summary follows here, sentence after sentence. '))
  await page.waitForTimeout(300)
  const box = await page.evaluate(`(() => { const box = ${TRANSCRIPT}.getBoundingClientRect(); return { x: box.x + box.width / 2, y: box.y + box.height / 2 } })()`)
  await page.mouse.move(box.x, box.y)
  for (let i = 0; i < 8; i += 1) { await page.mouse.wheel(0, -600); await page.waitForTimeout(60) }
  await page.waitForTimeout(500)
  for (let i = 0; i < 80; i += 1) {
    const gap = await page.evaluate(`(() => {
      const scroller = ${TRANSCRIPT}
      const foot = [...document.querySelectorAll('.chat__foot')].find(node => node.offsetParent)
      return Math.round(foot.getBoundingClientRect().top - scroller.querySelector('[data-key="${key}"]').getBoundingClientRect().bottom)
    })()`)
    if (gap > 60 && gap < 200) break
    await page.mouse.wheel(0, gap > 200 ? -100 : 100)
    await page.waitForTimeout(40)
  }
  await page.waitForTimeout(500)
  for (let i = 0; i < 2; i += 1) {
    await page.evaluate(() => window.turn.text('Still writing the summary, more words arrive. '))
    await page.waitForTimeout(150)
  }
  await page.waitForTimeout(400)
}

// Frames from the turn's end (the new request shown, then done 600ms later)
// until two seconds after the new request is drawn.
async function endWithNewRequest(page) {
  await page.evaluate(() => window.blockFrames.start())
  await page.waitForTimeout(100)
  await page.evaluate(() => { window.turn.ask('publish', { event: false }); window.turn.end({ requestsEvent: 'before', gap: 600 }) })
  await page.waitForFunction(`${TRANSCRIPT}.querySelector('[data-request-id="r-publish"]')`, null, { timeout: 10000 })
  await page.waitForTimeout(2000)
  return page.evaluate(() => window.blockFrames.stop())
}

const show = frames => frames.map(frame => `${frame.scrollTop}:${frame.blocks.map(block => `${block.kind}@${block.index}/${block.of}[${block.ids.join(',')}]${block.top},${block.height}${block.inView ? '!' : ''}`).join(';')}`).join(' ')

for (const [device, viewport, mobile] of SIZES) {
  test(`A request shown at the end of the answer's turn is first drawn at the end of its reply, nothing moving in the scrolled-up view (${device})`, { skip }, async () => {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await open(context, '&idle=1&carried=1')
      await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
      await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [role="radio"]')].find(option => option.textContent.includes('Formal')).click())
      await page.waitForTimeout(300)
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
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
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
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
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
