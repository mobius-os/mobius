/* The first tray import can be delayed or fail; neither fallback displays notices. */
import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { createServer } from 'vite'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const root = resolve(import.meta.dirname, '../../../..')
const fixture = '/src/components/NotificationsView/__tests__/notificationTray.fixture.jsx'
const { skip, launch } = await findChromium('the lazy notification tray test')
let vite, browser, cacheDir, origin

before(async () => {
  if (skip) return
  cacheDir = await mkdtemp(join(tmpdir(), 'notification-tray-vite-'))
  vite = await createServer({
    root, cacheDir, configLoader: 'runner', appType: 'custom', logLevel: 'error',
    server: { host: '127.0.0.1', port: 0, hmr: false, ws: false, watch: { ignored: () => true } },
    plugins: [{
      name: 'notification-tray-fixture',
      configureServer(server) {
        server.middlewares.use(async (req, res, next) => {
          if (req.url !== '/tray-test') return next()
          res.setHeader('content-type', 'text/html')
          res.end(await server.transformIndexHtml(req.url,
            `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="${fixture}"></script></body></html>`))
        })
      },
    }],
  })
  await vite.listen()
  origin = `http://127.0.0.1:${vite.httpServer.address().port}`
  browser = await launch()
})

after(async () => {
  await browser?.close()
  await vite?.close()
  if (cacheDir) await rm(cacheDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

async function visit(t, mode, history = () => []) {
  const context = await browser.newContext({ viewport: { width: 390, height: 797 } })
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  const release = Promise.withResolvers()
  t.after(async () => { release.resolve(); await context.close() })
  let seen = 0
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/api/notifications/seen-all') seen += 1
    const json = path === '/api/notifications' ? await history(new URL(route.request().url())) : { count: seen ? 0 : 1 }
    return route.fulfill({ json })
  })
  await page.route('**/NotificationsView.jsx*', async route => {
    const current = mode
    if (current === 'hold') await release.promise
    if (current === 'fail') await route.abort()
    else await route.continue()
  })
  await page.goto(`${origin}/tray-test`)
  await page.getByRole('button', { name: 'Notifications, 2 new', exact: true }).waitFor({ timeout: 15_000 })
  const bell = page.locator('.notification-bell')
  const panel = page.getByRole('region', { name: 'Notifications' })
  const unseen = () => page.evaluate(() => window.trayTest.unseen())
  return { page, bell, panel, unseen, release: release.resolve, seen: () => seen,
    allow: () => { mode = 'allow' } }
}

for (const mode of ['hold', 'fail']) {
  test(`an ${mode === 'hold' ? 'interrupted' : 'unsuccessful'} first download cannot dismiss What's New`, { skip }, async t => {
    const { page, bell, panel, unseen, release, allow, seen } = await visit(t, mode)
    await bell.click()
    if (mode === 'hold') {
      await page.getByText('Opening…', { exact: true }).waitFor()
      await page.keyboard.press('Escape')
      await page.getByText('Opening…', { exact: true }).waitFor({ state: 'hidden' })
      assert.equal(await bell.getAttribute('aria-expanded'), 'false')
      release()
    } else {
      await page.getByRole('alert').getByText("Couldn't open this panel.").waitFor()
    }
    assert.equal(await panel.count(), 0)
    allow()
    await page.reload()
    await bell.waitFor()
    await page.waitForFunction(() => window.trayTest)
    assert.equal(await unseen(), 1, 'notice must remain eligible after reload')
    assert.equal(seen(), 0, 'server arrivals must not be acknowledged by a fallback')
    await bell.click()
    await panel.getByRole('button', { name: 'Open Customization' }).waitFor()
  })
}

test('mounting the tray acknowledges notices already present or arriving during the download', { skip }, async t => {
  const { page, bell, panel, unseen, release, seen } = await visit(t, 'hold')
  await bell.click()
  await page.getByText('Opening…', { exact: true }).waitFor()
  await page.evaluate(() => window.trayTest.arrival())
  assert.equal(await unseen(), 1)
  assert.equal(await page.evaluate(() => window.trayTest.arrivalSeen), false)
  assert.equal(seen(), 0)
  const acknowledged = page.waitForResponse(response => new URL(response.url()).pathname === '/api/notifications/seen-all')
  release()
  await panel.getByRole('button', { name: 'Open Customization' }).waitFor()
  await acknowledged
  await panel.getByText('Arrived during loading').waitFor()
  await page.waitForFunction(() => window.trayTest.unseen() === 0 && window.trayTest.arrivalSeen)
  await bell.locator('.notification-bell__badge').waitFor({ state: 'hidden' })
  assert.equal(seen(), 1)
})

test('a slow history shows no loading words, and is marked busy until it arrives', { skip }, async t => {
  const history = Promise.withResolvers()
  t.after(() => history.resolve([]))
  const { bell, panel } = await visit(t, 'allow', () => history.promise)
  await bell.click()
  const busy = panel.locator('.notifications__content[aria-busy="true"]')
  await busy.waitFor()
  assert.doesNotMatch(await panel.innerText(), /loading/i)
  history.resolve([])
  await busy.waitFor({ state: 'detached' })
})

test('the first open paints the tray and its newest notifications at once, without a loading line', { skip }, async t => {
  const row = title => ({ id: title, title, source_type: 'agent', sent_at: '2026-10-12T12:00:00Z', read_at: null })
  let rows = [row('Before')]
  const { page, bell } = await visit(t, 'allow', () => rows)
  // The idle download; importing it again waits until it has run.
  await page.waitForFunction(() => performance.getEntriesByType('resource').some(entry => entry.name.includes('/NotificationsView.jsx')))
  await page.evaluate(() => import('/src/components/NotificationsView/NotificationsView.jsx'))
  // An arrival while the tray is closed is there on opening too.
  rows = [row('Arrived while closed'), ...rows]
  const refreshed = page.waitForResponse(async response => new URL(response.url()).pathname === '/api/notifications'
    && (await response.text()).includes('Arrived while closed'))
  await page.evaluate(() => window.trayTest.arrival())
  await refreshed
  await page.evaluate(() => new Promise(resolve => requestIdleCallback(resolve)))
  const opened = await bell.evaluate(async button => {
    let fallback = false
    const watch = new MutationObserver(() => { fallback ||= Boolean(document.querySelector('.lazy-panel-status')) })
    watch.observe(document.body, { subtree: true, childList: true })
    button.click()
    await new Promise(requestAnimationFrame)
    watch.disconnect()
    return { fallback, text: document.querySelector('#notification-preview')?.innerText ?? '' }
  })
  assert.equal(opened.fallback, false)
  for (const title of ['Before', 'Arrived while closed']) assert.ok(opened.text.includes(title), title)
})

test('a tap during the refresh for an arrival still shows it, and older rows page in after it', { skip }, async t => {
  const row = title => ({ id: title, title, source_type: 'agent', sent_at: '2026-10-12T12:00:00Z', read_at: null })
  let rows = Array.from({ length: 12 }, (_, index) => row(`Older ${index}`))
  let held = null
  const { page, bell, panel } = await visit(t, 'allow', async url => {
    const after = rows.findIndex(item => item.id === url.searchParams.get('before')) + 1
    const json = rows.slice(after, after + 8)
    if (held && !after) await held.promise
    return json
  })
  await page.waitForLoadState('networkidle')
  held = Promise.withResolvers()
  t.after(() => held.resolve())
  rows = [row('Just arrived'), ...rows]
  const refresh = page.waitForRequest(request => new URL(request.url()).pathname === '/api/notifications')
  await page.evaluate(() => window.trayTest.arrival())
  await refresh
  await bell.click()
  await panel.getByText('Older 0', { exact: true }).waitFor()
  // Long enough for the end of the short list to be seen and ask for more.
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 200)))
  held.resolve()
  await panel.getByText('Just arrived', { exact: true }).waitFor()
  await panel.getByText('Older 11', { exact: true }).waitFor()
})

for (const olderPage of ['loaded', 'still loading']) {
  test(`with older rows ${olderPage} at closing, a later arrival refreshes only the first page`, { skip }, async t => {
    const row = title => ({ id: title, title, source_type: 'agent', sent_at: '2026-10-12T12:00:00Z', read_at: null })
    const rows = Array.from({ length: 12 }, (_, index) => row(`Older ${index}`))
    const held = Promise.withResolvers()
    t.after(() => held.resolve())
    const cursors = []
    const { page, bell, panel } = await visit(t, 'allow', async url => {
      const before = url.searchParams.get('before')
      cursors.push(before)
      if (before && olderPage === 'still loading') await held.promise
      const after = rows.findIndex(item => item.id === before) + 1
      return rows.slice(after, after + 8)
    })
    await page.waitForLoadState('networkidle')
    const older = page.waitForRequest(request => request.url().includes('before='))
    await bell.click()
    await older
    if (olderPage === 'loaded') await panel.getByText('Older 11', { exact: true }).waitFor()
    await page.keyboard.press('Escape')
    await panel.waitFor({ state: 'detached' })
    held.resolve()
    await page.waitForLoadState('networkidle')
    cursors.length = 0
    await page.evaluate(() => window.trayTest.arrival())
    await page.waitForLoadState('networkidle')
    await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 500)))
    assert.deepEqual(cursors, [null])
    // The older rows page in again on the next open.
    await bell.click()
    await panel.getByText('Older 11', { exact: true }).waitFor()
  })
}

// Search and the shortcut list download when first opened. A download that
// fails then stays in that dialog's own closable notice; the header lives on.
for (const [open, module, name] of [
  ['openSearch', 'GlobalSearch', 'Search'],
  ['toggleShortcuts', 'KeyboardShortcutsDialog', 'Keyboard shortcuts'],
]) {
  test(`${name} downloads on first open, and a failed download stays in its own notice`, { skip }, async t => {
    const { page, bell, panel } = await visit(t, 'allow')
    let blocked = true
    let requests = 0
    await page.route(`**/${module}.jsx*`, route => {
      requests += 1
      return blocked ? route.abort() : route.continue()
    })
    await page.waitForFunction(() => window.trayTest)
    assert.equal(requests, 0)
    await page.evaluate(action => window.trayTest.openDialog(action), open)
    const notice = page.getByRole('alert').filter({ hasText: "Couldn't open this panel." })
    await notice.waitFor()
    assert.equal(requests, 1)
    await notice.getByRole('button', { name: 'Close' }).click()
    await notice.waitFor({ state: 'detached' })
    await bell.click()
    await panel.waitFor()

    blocked = false
    await page.reload()
    await page.waitForFunction(() => window.trayTest)
    await page.evaluate(action => window.trayTest.openDialog(action), open)
    await page.getByRole('dialog', { name }).waitFor()
  })
}
