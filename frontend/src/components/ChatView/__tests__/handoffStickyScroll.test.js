// An open wait in the foot's handoff stack, rendered in Chromium with the real
// WaitingChip and CSS (handoffStickyScroll.fixture.jsx), then scrolled:
// - ungrouped (three waits): the open wait's line stays pinned at the top of
//   the stack and a press there reaches it;
// - grouped (four waits, Handoffs summary open): the summary stays on top and
//   a press on its collapse control reaches the summary, not a wait line
//   pinned over it (Review Bot, PR #2671).
// At 360, 390 and 1280 px, in dark and light.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/handoffStickyScroll.fixture.jsx'
let vite, http, browser, viteCache, origin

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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted handoff scroll test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'handoff-sticky-vite-'))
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

async function open({ width, theme, waits }) {
  const context = await browser.newContext({ viewport: { width, height: 560 }, deviceScaleFactor: 1 })
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?waits=${waits}&theme=${theme}`)
  await page.waitForSelector('.chat__waits', { timeout: 60000 })
  return { context, page }
}

// Scroll the stack so the open card's top has passed the stack's top by
// `past` px (its details then run under where its line would sit), and say
// what a press at the centre of `selector` reaches.
async function scrollAndProbe(page, selector, past = 40) {
  return page.evaluate(({ selector, past }) => {
    const stack = document.querySelector('.chat__foot .chat__waits')
    const card = document.querySelector('.chat__wait-card--expanded')
    stack.scrollTop += card.getBoundingClientRect().top - stack.getBoundingClientRect().top + past
    const target = document.querySelector(selector)
    const box = target.getBoundingClientRect()
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
    return {
      scrolled: stack.scrollTop,
      overflow: stack.scrollHeight - stack.clientHeight,
      stackTop: stack.getBoundingClientRect().top,
      targetTop: box.top,
      reaches: !!hit && target.contains(hit),
      hit: hit ? `${hit.tagName.toLowerCase()}.${String(hit.className)}` : null,
    }
  }, { selector, past })
}

const SIZES = [360, 390, 1280]
const THEMES = ['dark', 'light']

test('ungrouped stack: an open wait keeps its line pinned and reachable while its details scroll', { skip }, async () => {
  for (const width of SIZES) for (const theme of THEMES) {
    const { context, page } = await open({ width, theme, waits: 3 })
    try {
      assert.equal(await page.locator('.chat__handoff-summary').count(), 0, 'three waits stay ungrouped')
      await page.locator('.chat__waits > .chat__wait-card .chat__wait-summary').first().click()
      await page.waitForSelector('.chat__waits > .chat__wait-card--expanded')
      const probe = await scrollAndProbe(page, '.chat__wait-card--expanded > .chat__wait-line')
      const at = `${width}px ${theme}`
      assert.ok(probe.overflow > 0, `${at}: the stack scrolls`)
      assert.ok(Math.abs(probe.targetTop - probe.stackTop) <= 1, `${at}: the open line is pinned at the stack's top (${probe.targetTop} vs ${probe.stackTop})`)
      assert.ok(probe.reaches, `${at}: a press on the pinned line reaches it, not ${probe.hit}`)
    } finally { await context.close() }
  }
})

test('grouped list: the Handoffs summary stays on top and its collapse control stays reachable', { skip }, async () => {
  for (const width of SIZES) for (const theme of THEMES) {
    const { context, page } = await open({ width, theme, waits: 4 })
    try {
      const summary = page.locator('.chat__handoff-summary .chat__wait-summary')
      if (await summary.getAttribute('aria-expanded') !== 'true') await summary.click()
      await page.waitForSelector('.chat__handoff-group .chat__wait-card')
      await page.locator('.chat__handoff-group .chat__wait-card .chat__wait-summary').first().click()
      await page.waitForSelector('.chat__handoff-group .chat__wait-card--expanded')
      const probe = await scrollAndProbe(page, '.chat__handoff-summary .chat__wait-summary')
      const at = `${width}px ${theme}`
      assert.ok(probe.overflow > 0, `${at}: the stack scrolls`)
      assert.ok(Math.abs(probe.targetTop - probe.stackTop) <= 1, `${at}: the summary is pinned at the stack's top`)
      assert.ok(probe.reaches, `${at}: a press on the summary reaches it, not ${probe.hit}`)
      await summary.click()
      assert.equal(await summary.getAttribute('aria-expanded'), 'false', `${at}: the summary collapses the list`)
    } finally { await context.close() }
  }
})
