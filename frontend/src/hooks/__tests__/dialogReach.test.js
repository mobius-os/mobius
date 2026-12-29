// A dialog in Chromium over a real page (dialogReach.fixture.jsx). What it
// covers and what it leaves in view are both out of reach by touch, keyboard,
// screen reader and text selection, and opening it costs the same however much
// is behind it.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { findChromium } from '../../lib/__tests__/chromium.mjs'
import { restyledBy } from '../../lib/__tests__/restyled.mjs'

const root = resolve(import.meta.dirname, '../../..')
const FIXTURE = '/src/hooks/__tests__/dialogReach.fixture.jsx'
let vite, http, browser, viteCache, origin

const { skip, launch } = await findChromium('the mounted dialog tests')

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'dialog-reach-vite-'))
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  http = createHttpServer(async (req, res) => {
    if (req.url.startsWith('/shell/')) {
      res.writeHead(200, { 'Content-Type': 'text/html' })
      res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><body style="margin:0"><div id="root"></div><script type="module" src="${FIXTURE}"></script></body></html>`))
    } else vite.middlewares(req, res)
  })
  await new Promise(resolve => http.listen(0, '127.0.0.1', resolve))
  origin = `http://127.0.0.1:${http.address().port}`
  browser = await launch()
})

after(async () => {
  await browser?.close()
  http?.closeAllConnections?.()
  if (http) await new Promise(resolve => http.close(resolve))
  if (vite) await vite.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

async function open({ rows = 30, top = 0, more = '' } = {}) {
  const page = await browser.newPage({ viewport: { width: 400, height: 700 }, hasTouch: true })
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?rows=${rows}&top=${top}${more}`)
  await page.getByText('Open', { exact: true }).waitFor({ timeout: 60000 })
  return page
}

const openDialog = async page => {
  await page.getByRole('button', { name: 'Open' }).click()
  await page.getByRole('dialog').waitFor()
}

const focusHolder = page => page.evaluate(() => (
  document.activeElement.closest('[role="dialog"]') ? 'dialog' : document.activeElement.textContent.slice(0, 20)))

// What a screen reader is offered.
async function spoken(page) {
  const session = await page.context().newCDPSession(page)
  const { nodes } = await session.send('Accessibility.getFullAXTree')
  await session.detach()
  return nodes.filter(node => !node.ignored && node.role?.value === 'button').map(node => node.name?.value)
}

for (const top of [0, 60]) {
  const over = top ? 'below a header it leaves in view' : 'over the whole page'
  test(`nothing behind a dialog ${over} can be used until it closes`, { skip }, async () => {
    const page = await open({ top })
    try {
      await openDialog(page)
      await page.evaluate(() => { window.used.length = 0 })
      assert.equal(await focusHolder(page), 'dialog')

      for (const y of [30, 90, 350, 600]) for (const x of [30, 200, 380]) await page.touchscreen.tap(x, y)
      for (const y of [210, 270]) await page.touchscreen.tap(130, y)
      assert.deepEqual(await page.evaluate(() => window.used), [], 'touch, also on what is drawn over the dialog')

      assert.deepEqual(await spoken(page), ['Close'], 'screen reader')

      await page.getByRole('button', { name: 'Close' }).focus()
      await page.keyboard.press('Control+a')
      assert.doesNotMatch(await page.evaluate(() => getSelection().toString()), /Message|Menu/, 'Select all')

      for (const key of [...Array(5).fill('Tab'), ...Array(5).fill('Shift+Tab')]) {
        await page.keyboard.press(key)
        assert.equal(await focusHolder(page), 'dialog', key)
      }
    } finally { await page.close() }
  })

  test(`a late focus() or a new app frame behind a dialog ${over} stays out of reach`, { skip }, async () => {
    const page = await open({ top })
    try {
      await openDialog(page)
      await page.evaluate(() => [...document.querySelectorAll('main button')].at(-1).focus())
      assert.equal(await focusHolder(page), 'dialog')
      await page.evaluate(() => {
        const frame = document.querySelector('iframe')
        frame.replaceWith(frame.cloneNode())
      })
      assert.equal(await page.evaluate(() => !!document.querySelector('iframe').closest('[inert]')), true)
    } finally { await page.close() }
  })

  test(`closing a dialog ${over} gives everything back`, { skip }, async () => {
    const page = await open({ top })
    try {
      const before = await spoken(page)
      await openDialog(page)
      await page.keyboard.press('Tab')
      await page.keyboard.press('Escape')
      await page.getByRole('dialog').waitFor({ state: 'detached' })
      assert.equal(await focusHolder(page), 'Open')
      assert.equal(await page.locator('[inert], [aria-hidden]').count(), 0)
      assert.deepEqual(await spoken(page), before)
      await page.evaluate(() => { window.used.length = 0 })
      await page.getByRole('button', { name: 'Copy 0' }).tap()
      assert.deepEqual(await page.evaluate(() => window.used), ['Copy 0'])
    } finally { await page.close() }
  })
}

test('a drawer that closes under a dialog neither uncovers the page nor stays readable once the dialog closes', { skip }, async () => {
  const page = await open({ more: '&drawer' })
  try {
    await page.evaluate(() => window.openDialog())
    await page.getByRole('dialog').waitFor()
    await page.evaluate(() => window.closeDrawer())
    assert.deepEqual(await spoken(page), ['Close'])
    await page.keyboard.press('Escape')
    await page.getByRole('dialog').waitFor({ state: 'detached' })
    const read = await spoken(page)
    assert.ok(read.includes('Open') && !read.includes('A chat'), JSON.stringify(read))
  } finally { await page.close() }
})

test('typing does not go on behind a dialog that has nothing to focus', { skip }, async () => {
  const page = await open({ more: '&bare' })
  try {
    await page.getByRole('textbox', { name: 'Message' }).press('Enter')
    await page.getByRole('dialog').waitFor()
    await page.keyboard.type('hello')
    assert.equal(await page.locator('main input').inputValue(), '')
  } finally { await page.close() }
})

test('find looks through the dialog only', { skip }, async () => {
  const page = await open()
  try {
    await openDialog(page)
    assert.equal(await page.locator('main[inert]').count(), 0)
    await page.keyboard.press('Control+f')
    assert.equal(await page.locator('main').evaluate(node => !!node.closest('[inert]')), true)
  } finally { await page.close() }
})

test('opening and closing a dialog restyles as little over a long page as over a short one', { skip }, async () => {
  const cost = async rows => {
    const page = await open({ rows })
    try {
      return [
        await restyledBy(page, () => openDialog(page)),
        await restyledBy(page, () => page.keyboard.press('Escape')),
      ]
    } finally { await page.close() }
  }
  const [short, long] = [await cost(10), await cost(1000)]
  assert.ok(long[0] <= short[0] + 10 && long[1] <= short[1] + 10, JSON.stringify({ short, long }))
})
