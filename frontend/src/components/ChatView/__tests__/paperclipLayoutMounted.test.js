// The question block's paperclip in the real App, in Chromium over an in-page
// fake backend (paperclipLayout.fixture.jsx), with one to three chats tiled
// side by side: nothing lies over any live paperclip. At five points inside
// each one, at phone and desktop sizes, alone and in tiled panes, the
// paperclip is what a press there reaches (a pane divider's grab once took the
// outer part of a left pane's paperclips). A press on one opens the chooser
// with no client error.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { DESKTOP_DENSITY, densityRound } from '../../../lib/desktopDensity.js'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/paperclipLayout.fixture.jsx'
let vite, http, browser, viteCache, origin

// As the other mounted tests: CI installs Playwright's Chromium and must run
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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted paperclip test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'paperclip-layout-vite-'))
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

async function open({ width, height = 900, panes = 1, touch = false, chooser = false }) {
  const context = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1, isMobile: touch, hasTouch: touch })
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  // Playwright intercepts file choosers only once a 'filechooser' listener
  // exists, and turns that on with a message it does not wait for. Added at
  // the press (waitForEvent), a loaded machine can open the chooser first:
  // headless Chromium then cancels it unseen and the wait times out. Armed
  // here, before the page loads, interception is on long before any press.
  if (chooser) page.on('filechooser', () => {})
  await page.goto(`${origin}/shell/?${panes === 1 ? 'chat=chat-secret-alpha' : `panes=${panes}`}`)
  await page.waitForFunction(count => document.querySelectorAll('label.qcard__attach').length >= count, 2 * Math.min(panes, 2), { timeout: 60000 })
  await page.waitForTimeout(1200)
  return { context, page }
}

// Every live paperclip: what a press at its centre and 3px inside each corner
// reaches, and how far its box sits from its chat's right edge.
function hitsInBrowser() {
  return [...document.querySelectorAll('label.qcard__attach')].filter(clip => clip.getBoundingClientRect().width).map(clip => {
    const box = clip.getBoundingClientRect()
    const chat = clip.closest('.chat').getBoundingClientRect()
    const points = [[(box.left + box.right) / 2, (box.top + box.bottom) / 2], [box.left + 3, box.top + 3],
      [box.right - 3, box.top + 3], [box.left + 3, box.bottom - 3], [box.right - 3, box.bottom - 3]]
    const hits = points.map(([x, y]) => {
      if (y < Math.max(chat.top, 0) || y > Math.min(chat.bottom, innerHeight)) return 'offscreen'
      const el = document.elementFromPoint(x, y)
      return el === clip || clip.contains(el) ? 'paperclip' : `${el?.tagName.toLowerCase()}.${el?.getAttribute('class')}`
    })
    return { hits, gap: Math.round(chat.right - box.right) }
  })
}
async function assertUncovered(page, label) {
  const atRest = await page.evaluate(hitsInBrowser)
  // Then each paperclip scrolled to the middle of its pane.
  await page.evaluate(() => {
    for (const clip of document.querySelectorAll('label.qcard__attach')) {
      const scroller = clip.closest('.chat__scroll')
      const box = clip.getBoundingClientRect()
      const area = scroller.getBoundingClientRect()
      scroller.scrollTop += (box.top - area.top) - area.height / 2
    }
  })
  await page.waitForTimeout(250)
  const centred = await page.evaluate(hitsInBrowser)
  assert.ok(atRest.length >= 2, `${label}: the live paperclips are drawn`)
  for (const [where, list] of [['at rest', atRest], ['centred', centred]]) {
    for (const { hits, gap } of list) {
      assert.ok(hits.some(hit => hit === 'paperclip'), `${label} ${where}: the paperclip is on screen`)
      assert.ok(hits.every(hit => hit === 'paperclip' || hit === 'offscreen'),
        `${label} ${where}: nothing lies over the paperclip ${gap}px from its chat's right edge: ${hits.join(', ')}`)
    }
  }
  return Math.min(...atRest.map(item => item.gap))
}

const LAYOUTS = [
  ['phone, one chat', { width: 360, panes: 1, touch: true }],
  ['desktop, one chat', { width: 1440, panes: 1 }],
  ['desktop, two tiled chats', { width: 1440, panes: 2 }],
  ['narrow desktop, two tiled chats', { width: 1024, panes: 2 }],
  ['wide desktop, three tiled chats', { width: 1920, panes: 3 }],
]
for (const [label, layout] of LAYOUTS) {
  test(`nothing lies over a live paperclip (${label})`, { skip }, async () => {
    const { context, page } = await open(layout)
    try {
      const gap = await assertUncovered(page, label)
      assert.ok(gap >= 4, `${label}: the narrowest gap to a chat's right edge is ${gap}px`)
    } finally { await context.close() }
  })
}

// In the shell's pane units (its inline size): the pane gap (paneModel
// PANE_GAP, 7px, in the whole-pixel desktop density on a desktop) plus 4px
// into each pane.
test('a mouse divider reaches 4px into each pane; a finger keeps its 44px grab', { skip }, async () => {
  for (const touch of [false, true]) {
    const { context, page } = await open({ width: 1024, panes: 2, touch })
    try {
      const { divider, dense } = await page.evaluate(() => ({
        divider: parseFloat(document.querySelector('.workspace__divider--v')?.style.width),
        dense: document.documentElement.classList.contains('mobius-desktop-density') && matchMedia('(min-width: 1024px)').matches,
      }))
      const width = touch ? 44 : (dense ? densityRound(7, DESKTOP_DENSITY) : 7) + 2 * 4
      assert.equal(divider, width, touch ? 'touch' : 'mouse')
    } finally { await context.close() }
  }
})

test('a press on a paperclip opens the chooser with no client error', { skip }, async () => {
  const { context, page } = await open({ width: 1440, panes: 2, chooser: true })
  try {
    const box = await page.locator('label.qcard__attach').first().boundingBox()
    const chooser = page.waitForEvent('filechooser', { timeout: 5000 })
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2)
    await (await chooser).setFiles({ name: 'shot.png', mimeType: 'image/png', buffer: Buffer.from('89504e470d0a1a0a', 'hex') })
    await page.waitForTimeout(1500)
    assert.deepEqual(await page.evaluate(() => window.clientErrors), [])
  } finally { await context.close() }
})

// The two chat-owned choosers may coexist; E2E must target the composer by role,
// whether or not an answer block is drawn.
test('composer attach hook selects exactly one input with and without an owner request', { skip }, async () => {
  for (const requests of [true, false]) {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } })
    try {
      const page = await context.newPage()
      await page.goto(`${origin}/shell/?chat=chat-secret-alpha&requests=${requests ? '1' : '0'}`)
      const surface = page.locator('[data-chat-surface="painted"]')
      await page.getByRole('textbox', { name: 'Message Möbius…' }).waitFor()
      assert.equal(await surface.locator('input[data-attach="composer"]').count(), 1)
      assert.equal(await surface.locator('input[data-attach="owner-answer"]').count(), 1)
      assert.equal(await surface.locator('input[type="file"]').count(), 2)
    } finally { await context.close() }
  }
})
