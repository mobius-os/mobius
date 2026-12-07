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
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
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
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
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
async function openAndAnswer(page, query, { every, follow = false }) {
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?chat=asks&${query}`)
  await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
  // The open settles (scroll restoration, the stream-open reconcile).
  await page.waitForFunction(() => {
    const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
    return scroller && scroller.scrollHeight > scroller.clientHeight
      && Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
  }, null, { timeout: 60000 })
  await page.waitForTimeout(1500)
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

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]

for (const [device, viewport, mobile] of SIZES) {
  for (const answered of ['every entry', 'one entry']) {
    test(`Submit at the bottom of the chat moves nothing until the turn's Thinking row is drawn (${device}, ${answered} answered)`, { skip }, async () => {
      const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
      try {
        const page = await context.newPage()
        await openAndAnswer(page, 'delay=150&start=300', { every: answered === 'every entry' })

        await page.evaluate(() => window.blockFrames.start())
        // A DOM click: a pointer click could scroll the button into view first.
        await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
        await page.waitForSelector('.chat__msg--pending-reply', { timeout: 10000 })
        await page.waitForTimeout(500)
        const frames = await page.evaluate(() => window.blockFrames.stop())

        const thinkingAt = frames.findIndex(frame => frame.thinking)
        assert.ok(thinkingAt > 0, 'the Thinking row arrives after the press')
        const tops = [...new Set(frames.map(frame => frame.top))]
        assert.deepEqual(tops, [frames[0].top],
          `the block's top never changes (${frames.length} frames, Thinking from frame ${thinkingAt}): ${describeFrames(frames)}`)
        assert.ok(frames.every(frame => frame.footer || frame.thinking),
          'the footer’s line is held until the Thinking row takes its place in the same frame')
      } finally {
        await context.close()
      }
    })
  }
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
          assert.ok(frames.at(-1).top < frames[0].top, 'the text grows the conversation and following resumes')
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
