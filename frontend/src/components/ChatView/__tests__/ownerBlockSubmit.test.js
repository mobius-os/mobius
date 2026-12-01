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

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]

for (const [device, viewport, mobile] of SIZES) {
  for (const answered of ['every entry', 'one entry']) {
    test(`Submit at the bottom of the chat moves nothing until the turn's Thinking row is drawn (${device}, ${answered} answered)`, { skip }, async () => {
      const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
      try {
        const page = await context.newPage()
        page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
        await page.goto(`${origin}/shell/?chat=asks&delay=150&start=300`)
        await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
        // The open settles (scroll restoration, the stream-open reconcile).
        await page.waitForFunction(() => {
          const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
          return scroller && scroller.scrollHeight > scroller.clientHeight
            && Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
        }, null, { timeout: 60000 })
        await page.waitForTimeout(1500)
        const choose = label => page.evaluate(text => [...document.querySelectorAll('.owner-requests-row [role="radio"]')]
          .find(option => option.textContent.includes(text)).click(), label)
        await choose('Publish')
        if (answered === 'every entry') {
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
          `the block's top never changes (${frames.length} frames, Thinking from frame ${thinkingAt}): ${
            frames.map(frame => `${frame.top}${frame.footer ? 'F' : ''}${frame.thinking ? 'T' : ''}`).join(' ')}`)
        assert.ok(frames.every(frame => frame.footer || frame.thinking),
          'the footer’s line is held until the Thinking row takes its place in the same frame')
      } finally {
        await context.close()
      }
    })
  }
}
