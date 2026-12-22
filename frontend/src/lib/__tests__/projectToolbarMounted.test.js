// The one bar over a file or artifact, drawn by Chromium in narrow panes
// (projectToolbar.fixture.jsx): everything the bar offers stays inside it and
// is what a press there reaches, with the rest in its ••• menu, which the
// keyboard can use; and full screen keeps a PDF's page buttons.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, readFile, rm, access, constants } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../..')
const FIXTURE = '/src/lib/__tests__/projectToolbar.fixture.jsx'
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
if (!found && process.env.CI) throw Error('Mounted Projects tests require Playwright Chromium in CI.')
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted toolbar test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'project-toolbar-vite-'))
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  http = createHttpServer(async (req, res) => {
    if (req.url.startsWith('/bar')) {
      res.writeHead(200, { 'Content-Type': 'text/html' })
      res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="${FIXTURE}"></script></body></html>`))
    } else if (req.url === '/vendor/pdfjs/pdf.worker.mjs') {
      // The image build copies PDF.js's worker there (Dockerfile).
      res.writeHead(200, { 'Content-Type': 'text/javascript' })
      res.end(await readFile(createRequire(import.meta.url).resolve('pdfjs-dist/build/pdf.worker.mjs')))
    } else vite.middlewares(req, res)
  })
  await new Promise(resolve => http.listen(0, '127.0.0.1', resolve))
  origin = `http://127.0.0.1:${http.address().port}`
  browser = await found.chromium.launch({ executablePath: found.executablePath, args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'] })
})

after(async () => {
  await browser?.close()
  http?.closeAllConnections?.()
  if (http) await new Promise(resolve => http.close(resolve))
  if (vite) await vite.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

async function open({ show, width, name = false, status = '' }) {
  // A touch pointer has the larger buttons, so it is the tighter case.
  const context = await browser.newContext({ viewport: { width: Math.max(width, 1000), height: 700 }, hasTouch: true, isMobile: true })
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/bar?show=${show}&width=${width}&name=${name ? 1 : 0}&status=${status}`)
  await page.waitForSelector('.project-toolbar', { timeout: 20000 })
  return { page, button: label => page.locator('.project-toolbar').getByRole('button', { name: label, exact: true }) }
}

// Each visible button of the bar that is cut off by its pane, or lies under
// something else at its middle or just inside either end.
function unreachable(page) {
  return page.evaluate(() => {
    const bar = document.querySelector('.project-toolbar').getBoundingClientRect()
    return [...document.querySelectorAll('.project-toolbar__row button, .project-toolbar__row a')].filter(node => node.offsetParent && !node.closest('.m-menu')).flatMap(node => {
      const box = node.getBoundingClientRect()
      const y = (box.top + box.bottom) / 2
      const reached = box.left >= bar.left && box.right <= bar.right
        && [box.left + 3, (box.left + box.right) / 2, box.right - 3].every(x => node.contains(document.elementFromPoint(x, y)))
      return reached ? [] : [node.getAttribute('aria-label') || node.textContent]
    })
  })
}
const menuLabels = page => page.locator('.project-toolbar__menu [role^="menuitem"]').allTextContents().then(labels => labels.map(label => label.trim()))

for (const width of [360, 390, 560, 720]) {
  for (const name of [false, true]) {
    const where = `${width}px${name ? ', with its name in the bar' : ''}`
    test(`a website keeps its two widths, Reload and its actions at ${where}`, { skip }, async () => {
      const { page, button } = await open({ show: 'website', width, name })
      await button('Reload').waitFor()
      assert.deepEqual(await unreachable(page), [])
      await button('Phone').click()
      assert.equal(await button('Phone').getAttribute('aria-pressed'), 'true')
      await button('Desktop').click()
      assert.equal(await button('Desktop').getAttribute('aria-pressed'), 'true')
      await page.context().close()
    })

    for (const status of ['stale', 'error']) test(`a PDF (${status}) keeps its pages, Download and Rebuild at ${where}`, { skip }, async () => {
      const { page, button } = await open({ show: 'pdf', width, name, status })
      await page.waitForSelector('[aria-label="Page 1 of 2"]', { timeout: 20000 })
      assert.deepEqual(await unreachable(page), [])
      const wide = await button('Download').isVisible()
      if (!wide) await button('More actions').click()
      const offered = wide ? ['Download', 'Rebuild'] : await menuLabels(page)
      for (const label of ['Download', 'Rebuild']) assert.ok(offered.includes(label), `${label} in ${offered}`)
      if (wide) for (const label of offered) assert.ok(await button(label).isVisible(), label)
      await page.context().close()
    })

    test(`a changed file being edited, with a failed save, keeps Done at ${where}`, { skip }, async () => {
      const { page, button } = await open({ show: 'editor', width, name })
      // A file asked for by name, as the fixture's own page does, opens to edit.
      if (!name) await button('Edit').click()
      const box = page.locator('.cm-content')
      await box.click()
      await page.keyboard.type('More ')
      await page.getByText('Not saved', { exact: true }).waitFor({ timeout: 15000 })
      await button('Changes').click()
      assert.deepEqual(await unreachable(page), [])
      assert.ok(await button('Done').isVisible())
      if (await button('More actions').isVisible()) {
        await button('More actions').click()
        assert.deepEqual(await menuLabels(page), ['Side by side', 'Inline'])
      }
      await page.context().close()
    })
  }
}

test('the ••• menu takes the keyboard: first row, arrows, and Escape back to its button', { skip }, async () => {
  const { page, button } = await open({ show: 'pdf', width: 390 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]', { timeout: 20000 })
  const focused = () => page.evaluate(() => document.activeElement.getAttribute('aria-label') || document.activeElement.textContent.trim())
  await button('More actions').focus()
  await page.keyboard.press('Enter')
  assert.equal(await focused(), 'Zoom in')
  await page.keyboard.press('ArrowDown')
  assert.equal(await focused(), 'Zoom out')
  await page.keyboard.press('End')
  assert.equal(await focused(), 'Full screen')
  await page.keyboard.press('Home')
  await page.keyboard.press('Enter')
  assert.equal(await focused(), 'Zoom in', 'zooming again needs no reopening')
  await page.keyboard.press('Escape')
  assert.equal(await focused(), 'More actions')
  assert.equal(await page.locator('[role="menu"]').count(), 0)
  await page.context().close()
})

test('a PDF’s pages turn in full screen, under the same one bar', { skip }, async () => {
  const { page } = await open({ show: 'pdf', width: 900 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]', { timeout: 20000 })
  await page.locator('.project-toolbar').getByRole('button', { name: 'Full screen' }).click()
  await page.waitForFunction(() => document.fullscreenElement)
  const inside = page.locator(':fullscreen')
  await inside.getByRole('button', { name: 'Next PDF page' }).click()
  await inside.locator('[aria-label="Page 2 of 2"]').waitFor()
  assert.equal(await page.locator('.project-toolbar').count(), 1)
  await inside.getByRole('button', { name: 'Exit full screen' }).click()
  await page.waitForFunction(() => !document.fullscreenElement)
  await page.context().close()
})
