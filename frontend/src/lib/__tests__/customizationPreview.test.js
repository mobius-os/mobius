// Settings → Customization in Chromium (customizationPreview.fixture.jsx): the
// real page, with the test answering its /api/theme requests in a chosen order.
// Only the latest action may paint (Review Bot, PR #2683):
// - leaving while a preview is on its way puts the saved theme back for good;
// - Cancel, then a new pick: the older Cancel answer never paints over it;
// - Save while a preview is on its way: the late preview never repaints, and
//   choices stay locked until Save answers;
// - Cancel puts the saved theme back from the shell's own copy, without the
//   network; with no copy and no network the preview stays, with its bar.
// And each choice group moves with the arrow keys, one Tab stop per group.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../..')
const FIXTURE = '/src/lib/__tests__/customizationPreview.fixture.jsx'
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
if (!found && process.env.CI) throw Error('Mounted Customization tests require Playwright Chromium in CI.')
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted Customization test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'customization-vite-'))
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

const ACCENTS = [{ value: '#22d3ee', label: 'Cyan' }, { value: '#ebbcba', label: 'Rose' }]
const theme = (name, extra = {}) => ({ css: `:root { --fixture: ${name}; }`, bg: '#000000', mode: 'dark', ...extra })
const json = (route, body) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })

// Holds every /api request until the test answers it.
function intercept(page) {
  const held = []
  let wake = () => {}
  // Only the API: the page's own modules live under /src/api/ too.
  page.route((url) => url.pathname.startsWith('/api/'), (route) => { held.push(route); wake() })
  return async function take(method, path) {
    const deadline = Date.now() + 30000
    for (;;) {
      const index = held.findIndex((route) => route.request().method() === method
        && new URL(route.request().url()).pathname === path)
      if (index >= 0) return held.splice(index, 1)[0]
      if (Date.now() > deadline) throw Error(`no ${method} ${path} request`)
      await new Promise((resolve) => { wake = resolve; setTimeout(resolve, 100) })
    }
  }
}

async function open({ seed = true } = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 })
  const page = await context.newPage()
  page.on('pageerror', (error) => process.stderr.write(`Browser exception: ${error.stack}\n`))
  const take = intercept(page)
  await page.goto(`${origin}/shell/?seed=${seed ? 1 : 0}`)
  await json(await take('GET', '/api/theme/customization'), {
    customization: {}, accents: ACCENTS, corners: ['sharp', 'default', 'round'],
    sidebar: ['shown', 'icons', 'hidden', 'auto'], text: ['default', 'large'],
    density: ['comfortable', 'compact'], chat_width: ['normal', 'wide'],
  })
  await page.getByRole('radio', { name: 'Cyan' }).waitFor({ timeout: 60000 })
  return { context, page, take }
}

const painted = (page) => page.evaluate(() => /--fixture: ([\w-]+)/.exec(document.getElementById('mobius-theme')?.textContent || '')?.[1])
async function paintedSoon(page, name) {
  await page.waitForFunction((name) => document.getElementById('mobius-theme')?.textContent.includes(`--fixture: ${name};`), name, { timeout: 5000 })
}
const settle = (page) => page.waitForTimeout(300)
const bar = (page) => page.getByRole('region', { name: 'Unsaved changes' })

test('leaving while a preview is on its way keeps the saved theme', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await bar(page).waitFor()
    const late = await take('POST', '/api/theme/customization/preview')
    await page.evaluate(() => window.__leave())
    await paintedSoon(page, 'saved')
    await json(late, theme('cyan'))
    await settle(page)
    assert.equal(await painted(page), 'saved')
  } finally { await context.close() }
})

test('an older Cancel answer never paints over a newer pick', { skip }, async () => {
  const { context, page, take } = await open({ seed: false })
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Cancel' }).click()
    const restore = await take('GET', '/api/theme')
    await page.getByRole('radio', { name: 'Rose' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('rose'))
    await paintedSoon(page, 'rose')
    await json(restore, theme('saved'))
    await settle(page)
    assert.equal(await painted(page), 'rose')
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).getAttribute('aria-checked'), 'true')
  } finally { await context.close() }
})

test('Save locks the choices and a preview answering late never repaints', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    const late = await take('POST', '/api/theme/customization/preview')
    await page.getByRole('button', { name: 'Save' }).click()
    const write = await take('PUT', '/api/theme/customization')
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), true)
    await json(write, theme('saved-cyan', { customization: { accent: '#22d3ee' } }))
    await paintedSoon(page, 'saved-cyan')
    await json(late, theme('cyan'))
    await settle(page)
    assert.equal(await painted(page), 'saved-cyan')
    assert.equal(await bar(page).count(), 0)
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'true')
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), false)
  } finally { await context.close() }
})

test('Cancel puts the saved theme back without the network', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Cancel' }).click()
    await paintedSoon(page, 'saved')
    assert.equal(await bar(page).count(), 0)
  } finally { await context.close() }
})

test('with no saved copy and no network, Cancel keeps the preview and its bar', { skip }, async () => {
  const { context, page, take } = await open({ seed: false })
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Cancel' }).click()
    await (await take('GET', '/api/theme')).abort()
    await page.getByText('Could not put the saved look back').waitFor({ timeout: 5000 })
    assert.equal(await painted(page), 'cyan')
    assert.equal(await bar(page).count(), 1)
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'true')
  } finally { await context.close() }
})

test('arrow keys move the choice within a group, one Tab stop each', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    const stops = await page.evaluate(() => [...document.querySelectorAll('[role="radiogroup"]')]
      .map((group) => group.querySelectorAll('[role="radio"]:not([tabindex="-1"])').length))
    assert.ok(stops.length >= 6 && stops.every((count) => count === 1), String(stops))
    await page.getByRole('radio', { name: 'Theme' }).focus()
    await page.keyboard.press('ArrowRight')
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'true')
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'Cyan')
    await page.keyboard.press('End')
    await json(await take('POST', '/api/theme/customization/preview'), theme('rose'))
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).getAttribute('aria-checked'), 'true')
    await paintedSoon(page, 'rose')
    // Past the last swatch it wraps to Theme, the saved look (no preview request).
    await page.keyboard.press('ArrowRight')
    await paintedSoon(page, 'saved')
    assert.equal(await page.getByRole('radio', { name: 'Theme' }).getAttribute('aria-checked'), 'true')
    await page.getByRole('radio', { name: 'Default' }).first().focus()
    await page.keyboard.press('ArrowRight')
    await json(await take('POST', '/api/theme/customization/preview'), theme('round'))
    assert.equal(await page.getByRole('radio', { name: 'Round' }).getAttribute('aria-checked'), 'true')
  } finally { await context.close() }
})
