// Settings → Customization in Chromium (customizationPreview.fixture.jsx): the
// real page, with the test answering its /api/theme requests in a chosen order.
// Only the latest action may paint (Review Bot, PR #2683):
// - leaving while a preview is on its way puts the saved theme back for good;
// - Cancel, then a new pick: the older Cancel answer never paints over it;
// - Save while a preview is on its way: the late preview never repaints, and
//   choices stay locked until Save answers;
// - Cancel puts the saved theme back from the shell's own copy, without the
//   network; with no copy and no network the preview stays, with its bar.
// Round two:
// - a preview whose View Transition paints after Cancel is dropped at paint time;
// - a newly saved theme (the light/dark switch's answer) shows the unsaved
//   preview again on top of it;
// - Save or Reset still on its way when the page is left and reopened keeps
//   the reopened page locked, then shows what was saved, and the next Save
//   starts from it.
// Round three: a refused Save settles the paint as well as the lock, after
// Back, after a reopen, and on the same visit.
// Round four: putting the saved theme back outlives the page that asked for
// it (a refusal on a reopened page, Cancel), and only a newer action wins.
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

const ACCENTS = [{ value: '#8b6cf7', label: 'Möbius' }, { value: '#22d3ee', label: 'Cyan' }, { value: '#ebbcba', label: 'Rose' }]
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

const CHOICES = {
  accents: ACCENTS, theme_accent: '#8b6cf7', corners: ['sharp', 'default', 'round'],
  sidebar: ['shown', 'icons', 'hidden', 'auto'], text: ['default', 'large'],
  density: ['comfortable', 'compact'], chat_width: ['normal', 'wide'],
}
const answerChoices = async (take, customization = {}) => json(await take('GET', '/api/theme/customization'), { customization, ...CHOICES })

async function open({ seed = true, width = 1280, pane = 0 } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 }, deviceScaleFactor: 1 })
  const page = await context.newPage()
  page.on('pageerror', (error) => process.stderr.write(`Browser exception: ${error.stack}\n`))
  const take = intercept(page)
  await page.goto(`${origin}/shell/?seed=${seed ? 1 : 0}&pane=${pane}`)
  await answerChoices(take)
  await page.getByRole('radio', { name: 'Cyan' }).waitFor({ timeout: 60000 })
  return { context, page, take }
}

const painted = (page) => page.evaluate(() => /--fixture: ([\w-]+)/.exec(document.getElementById('mobius-theme')?.textContent || '')?.[1])
async function paintedSoon(page, name) {
  await page.waitForFunction((name) => document.getElementById('mobius-theme')?.textContent.includes(`--fixture: ${name};`), name, { timeout: 5000 })
}
const settle = (page) => page.waitForTimeout(300)
const bar = (page) => page.getByRole('region', { name: 'Unsaved changes' })
// Leave Customization, then open it again as a new visit (two renders, so the
// page really unmounts in between).
async function reopen(page) {
  await page.evaluate(() => window.__leave())
  await page.waitForFunction(() => !document.querySelector('.customize'))
  await page.evaluate(() => window.__open())
}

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
    const accent = page.getByRole('radiogroup', { name: 'Accent color', exact: true })
    const themeAccent = accent.getByRole('radio', { name: 'Möbius (default)', exact: true })
    const background = page.getByRole('radiogroup', { name: 'Background', exact: true })
    const themeBackground = background.getByRole('radio', { name: "Theme's own background", exact: true })
    const corners = page.getByRole('radiogroup', { name: 'Corner style', exact: true })
    await themeAccent.focus()
    await page.keyboard.press('ArrowRight')
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    assert.equal(await accent.getByRole('radio', { name: 'Cyan', exact: true }).getAttribute('aria-checked'), 'true')
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'Cyan')
    await page.keyboard.press('End')
    await json(await take('POST', '/api/theme/customization/preview'), theme('rose'))
    assert.equal(await accent.getByRole('radio', { name: 'Rose', exact: true }).getAttribute('aria-checked'), 'true')
    await paintedSoon(page, 'rose')
    // Past the last swatch it wraps to the default, the saved look (no preview request).
    await page.keyboard.press('ArrowRight')
    await paintedSoon(page, 'saved')
    assert.equal(await themeAccent.getAttribute('aria-checked'), 'true')
    assert.equal(await themeBackground.getAttribute('aria-checked'), 'true')
    await corners.getByRole('radio', { name: 'Default', exact: true }).focus()
    await page.keyboard.press('ArrowRight')
    await json(await take('POST', '/api/theme/customization/preview'), theme('round'))
    assert.equal(await corners.getByRole('radio', { name: 'Round', exact: true }).getAttribute('aria-checked'), 'true')
  } finally { await context.close() }
})

test('a preview whose View Transition paints after Cancel never lands', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    // Hold every View Transition's DOM update until the test lets it run.
    await page.evaluate(() => {
      window.__held = []
      document.startViewTransition = (update) => {
        window.__held.push(update)
        return { finished: new Promise(() => {}), ready: new Promise(() => {}) }
      }
    })
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await page.waitForFunction(() => window.__held.length === 1)
    await page.getByRole('button', { name: 'Cancel' }).click()
    await paintedSoon(page, 'saved')
    await page.evaluate(() => window.__held.forEach((update) => update()))
    await settle(page)
    assert.equal(await painted(page), 'saved')
    assert.equal(await bar(page).count(), 0)
  } finally { await context.close() }
})

test('a newly saved theme (the light/dark switch) shows the unsaved preview again over it', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.evaluate(() => window.__adopt({ css: ':root { --fixture: saved-light; }', bg: '#ffffff', mode: 'light' }))
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan-light', { bg: '#ffffff', mode: 'light' }))
    await paintedSoon(page, 'cyan-light')
    assert.equal(await bar(page).count(), 1)
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'true')
  } finally { await context.close() }
})

test('Save on its way when the page is left and reopened: locked, then the saved choices', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await page.getByRole('button', { name: 'Save' }).click()
    const write = await take('PUT', '/api/theme/customization')
    await reopen(page)
    await answerChoices(take) // the reopened page reads before the write lands
    await page.getByRole('radio', { name: 'Rose' }).waitFor()
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), true)
    await json(write, theme('saved-cyan', { customization: { accent: '#22d3ee' } }))
    await paintedSoon(page, 'saved-cyan')
    await page.waitForFunction(() => document.querySelector('[aria-label="Cyan"]')?.getAttribute('aria-checked') === 'true')
    assert.equal(await page.getByRole('button', { name: 'Reset to defaults' }).isDisabled(), false)
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), false)
    // The next Save starts from what was saved.
    await page.getByRole('radio', { name: 'Large' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('large'))
    await page.getByRole('button', { name: 'Save' }).click()
    const next = await take('PUT', '/api/theme/customization')
    assert.deepEqual(JSON.parse(next.request().postData()), { accent: '#22d3ee', text: 'large' })
    await json(next, theme('saved-large', { customization: { accent: '#22d3ee', text: 'large' } }))
  } finally { await context.close() }
})

// Round three: a refused write settles the screen as well as the lock.
const refuse = (route) => route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: 'Saving is paused.' }) })
const reason = (page) => page.getByText('Saving is paused.')

test('Save refused after Back: the saved theme comes back and the next visit says why', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Save' }).click()
    const write = await take('PUT', '/api/theme/customization')
    await page.evaluate(() => window.__leave())
    await page.waitForFunction(() => !document.querySelector('.customize'))
    await settle(page)
    assert.equal(await painted(page), 'cyan', 'a write on its way paints its own answer')
    await refuse(write)
    await paintedSoon(page, 'saved')
    await page.evaluate(() => window.__open())
    await answerChoices(take)
    await reason(page).waitFor()
    assert.equal(await painted(page), 'saved')
    assert.equal(await bar(page).count(), 0)
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'false')
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), false)
  } finally { await context.close() }
})

test('Save refused after the page is reopened: the reopened page paints the saved theme and says why', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Save' }).click()
    const write = await take('PUT', '/api/theme/customization')
    await reopen(page)
    await answerChoices(take)
    await page.getByRole('radio', { name: 'Rose' }).waitFor()
    await refuse(write)
    await paintedSoon(page, 'saved')
    await reason(page).waitFor()
    assert.equal(await bar(page).count(), 0)
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), false)
  } finally { await context.close() }
})

test('Save refused on the same visit: the choices, their preview and the bar stay, with the reason', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Save' }).click()
    await refuse(await take('PUT', '/api/theme/customization'))
    await reason(page).waitFor()
    await settle(page)
    assert.equal(await painted(page), 'cyan')
    assert.equal(await bar(page).count(), 1)
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'true')
    assert.equal(await page.getByRole('button', { name: 'Save' }).isDisabled(), false)
  } finally { await context.close() }
})

// Holds every View Transition's DOM update until `release` lets them run.
const holdPaints = (page) => page.evaluate(() => {
  window.__held = []
  document.startViewTransition = (update) => {
    window.__held.push(update)
    return { finished: new Promise(() => {}), ready: new Promise(() => {}) }
  }
})
const heldPaints = (page, count) => page.waitForFunction((count) => window.__held.length >= count, count)
const release = (page) => page.evaluate(() => { const held = window.__held.splice(0); held.forEach((update) => update()) })

test('Save refused on a reopened page left before its rollback paints: the saved theme still lands, the reason waits', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await page.getByRole('button', { name: 'Save' }).click()
    const write = await take('PUT', '/api/theme/customization')
    await reopen(page)
    await answerChoices(take)
    await page.getByRole('radio', { name: 'Rose' }).waitFor()
    await holdPaints(page)
    await refuse(write)
    await reason(page).waitFor()
    await heldPaints(page, 1)
    assert.equal(await painted(page), 'cyan', 'the rollback is held in its View Transition')
    await page.evaluate(() => window.__leave())
    await page.waitForFunction(() => !document.querySelector('.customize'))
    await release(page)
    await settle(page)
    assert.equal(await painted(page), 'saved', 'leaving the page does not drop the rollback')
    await page.evaluate(() => window.__open())
    await answerChoices(take)
    await reason(page).waitFor()
    assert.equal(await bar(page).count(), 0)
    assert.equal(await page.getByRole('radio', { name: 'Cyan' }).getAttribute('aria-checked'), 'false')
  } finally { await context.close() }
})

test('Cancel, then Back before its paint lands: the saved theme still lands', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await holdPaints(page)
    await page.getByRole('button', { name: 'Cancel' }).click()
    await heldPaints(page, 1)
    await page.evaluate(() => window.__leave())
    await page.waitForFunction(() => !document.querySelector('.customize'))
    await release(page)
    await settle(page)
    assert.equal(await painted(page), 'saved')
  } finally { await context.close() }
})

test('a rollback still on its way gives way to a newer pick on the next visit', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await paintedSoon(page, 'cyan')
    await holdPaints(page)
    await page.getByRole('button', { name: 'Cancel' }).click()
    await heldPaints(page, 1)
    await reopen(page)
    await answerChoices(take)
    await page.getByRole('radio', { name: 'Rose' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('rose'))
    await heldPaints(page, 2)
    await release(page)
    await settle(page)
    assert.equal(await painted(page), 'rose', 'the older rollback never paints over the newer pick')
    assert.equal(await bar(page).count(), 1)
  } finally { await context.close() }
})

test('Reset on its way when the page is left and reopened: locked, then the defaults', { skip }, async () => {
  const { context, page, take } = await open()
  try {
    await page.getByRole('radio', { name: 'Cyan' }).click()
    await json(await take('POST', '/api/theme/customization/preview'), theme('cyan'))
    await page.getByRole('button', { name: 'Save' }).click()
    await json(await take('PUT', '/api/theme/customization'), theme('saved-cyan', { customization: { accent: '#22d3ee' } }))
    await page.waitForFunction(() => document.querySelector('[aria-label="Cyan"]')?.getAttribute('aria-checked') === 'true')
    await page.getByRole('button', { name: 'Reset to defaults' }).click()
    const write = await take('DELETE', '/api/theme/customization')
    await reopen(page)
    await answerChoices(take, { accent: '#22d3ee' })
    await page.getByRole('radio', { name: 'Rose' }).waitFor()
    assert.equal(await page.getByRole('radio', { name: 'Rose' }).isDisabled(), true)
    await json(write, theme('saved', { customization: {} }))
    await paintedSoon(page, 'saved')
    await page.waitForFunction(() => document.querySelector('[aria-label="Möbius (default)"]')?.getAttribute('aria-checked') === 'true')
    assert.equal(await page.getByRole('button', { name: 'Reset to defaults' }).isDisabled(), true)
  } finally { await context.close() }
})

// The Sidebar row's four choices in a narrow Settings pane: Builder's 280px
// minimum and a 320px phone wrap them two by two inside the card, in DOM
// order; a 390px phone and a wide pane keep one row.
for (const [label, options, rows] of [['a 280px pane', { pane: 280 }, 2], ['a 320px pane', { pane: 320 }, 2],
  ['a 390px pane', { pane: 390 }, 1], ['a wide pane', {}, 1]]) {
  test(`the Sidebar choices stay inside their card in ${label}`, { skip }, async () => {
    const { context, page } = await open(options)
    try {
      const layout = await page.evaluate(() => {
        const group = document.querySelector('[aria-labelledby="customize-sidebar-title"]')
        const card = group.closest('.settings-list').getBoundingClientRect()
        const boxes = [...group.children].map((option) => option.getBoundingClientRect())
        return {
          inside: boxes.every((box) => box.left >= card.left + 1 && box.right <= card.right - 1),
          rows: new Set(boxes.map((box) => Math.round(box.top))).size,
          order: boxes.every((box, i) => i === 0 || box.top > boxes[i - 1].top || box.left > boxes[i - 1].left),
          minWidth: Math.min(...boxes.map((box) => box.width)),
        }
      })
      assert.equal(layout.inside, true, JSON.stringify(layout))
      assert.equal(layout.order, true)
      assert.equal(layout.rows, rows, JSON.stringify(layout))
      assert.ok(layout.minWidth >= 64, JSON.stringify(layout))
    } finally { await context.close() }
  })
}
