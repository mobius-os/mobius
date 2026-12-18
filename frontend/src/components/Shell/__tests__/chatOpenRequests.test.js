// Opening a chat pins its network cost: the real App runs in Chromium over an
// in-page fake backend, and every /api request it makes is recorded.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import * as paneModel from '../paneModel.js'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/Shell/__tests__/chatOpen.fixture.jsx'
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
let vite, http, browser, context, page, viteCache, origin

const { skip, launch } = await findChromium('the mounted chat-open test')

async function setup() {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'chat-open-vite-'))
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
  browser = await launch()
}

// Every test starts from a new browser context (an empty profile), so no test
// depends on the persisted workspace or query cache another one left behind.
// The viewport is the narrow phone where the slow open was measured. Playwright
// keeps the page focused, so window focus (a real reconciliation trigger) never
// fires at a load-dependent moment inside a measured window.
async function freshVisit(path, { desktop = false, init } = {}) {
  await context?.close()
  context = await browser.newContext(desktop
    ? { viewport: { width: 1400, height: 900 }, deviceScaleFactor: 1 }
    : { viewport: { width: 426, height: 900 }, deviceScaleFactor: 1, isMobile: true })
  if (init) await context.addInitScript(...init)
  page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}${path}`)
}
const evaluate = expression => page.evaluate(expression)
const until = (expression, timeout = 60000) => page.waitForFunction(expression, null, { timeout })

// Web-push registration retries on its own schedule and is not chat-open work.
const chatOpenWork = request => !request.includes('/api/push/')
// Waits for the open's own completion signals first, then for a quiet period,
// so a slow machine pausing mid-open is not mistaken for the end.
async function settle({ quietMs = 1500, timeout = 60000 } = {}) {
  const deadline = Date.now() + timeout
  let seen = -1
  let quietSince = Date.now()
  while (Date.now() < deadline) {
    const count = (await evaluate('window.chatOpen.peek()')).filter(chatOpenWork).length
    if (count !== seen) { seen = count; quietSince = Date.now() }
    else if (Date.now() - quietSince >= quietMs) return
    await sleep(100)
  }
  throw Error('Requests never settled')
}
async function take() {
  return (await evaluate('window.chatOpen.take()')).filter(chatOpenWork)
}
const painted = chatId => `!!document.querySelector('[data-chat-surface="painted"][data-chat-id="${chatId}"]')`
const requested = entry => `window.chatOpen.peek().includes(${JSON.stringify(entry)})`
const count = (requests, entry) => requests.filter(request => request === entry).length
// The open is complete once its chat is painted and the system stream's
// reconnect barrier has read the chat list.
async function openSettled(chatId) {
  await until(`!!window.chatOpen?.systemOpened && ${painted(chatId)} && ${requested('/api/chats')}`)
  await settle()
}
// The drawer's rows leave the accessibility tree while it is closed, so a role
// locator finds only buttons the owner could tap; click() waits for one.
const button = label => page.getByRole('button', { name: label, exact: true })

before(setup)

after(async () => {
  await browser?.close()
  http?.closeAllConnections?.()
  if (http) await new Promise(resolve => http.close(resolve))
  if (vite) await vite.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

async function checkRecentsReturn(collapse, leave) {
  await freshVisit('/shell/?chat=target&pinned', { desktop: true })
  await until(painted('target'))
  const target = page.locator('[data-drawer-key="chat:target"]')
  const heading = page.locator('.drawer__date-toggle').first()
  await target.waitFor()
  await collapse(heading)
  await target.waitFor({ state: 'detached' })
  assert.equal(await heading.getAttribute('aria-expanded'), 'false')

  await leave()
  assert.equal(await heading.getAttribute('aria-expanded'), 'false')
  await page.goBack()
  await until(painted('target'))
  await target.waitFor()
  assert.equal(await heading.getAttribute('aria-expanded'), 'true')
  assert.equal(await target.getAttribute('aria-current'), 'page')
}

test('returning from a pin reopens Recents but a same-visit collapse sticks', { skip }, async () => {
  await checkRecentsReturn(heading => heading.click(), async () => {
    await page.locator('[data-pinned-key="chat:pinned"]').click()
    await until(painted('pinned'))
  })
})

test('returning from Projects reopens Recents after a keyboard collapse', { skip }, async () => {
  await checkRecentsReturn(heading => heading.press('Space'), async () => {
    await button('Projects').click()
    await page.locator('.drawer__item--projects[aria-current="page"]').waitFor()
  })
})

test('a deep link reads only the chat it opens, without a startup recovery read', { skip }, async () => {
  // A first visit leaves `previous` open in the persisted workspace.
  await freshVisit('/shell/?chat=previous')
  await openSettled('previous')
  // A later visit straight to another chat, with every persisted read stale.
  await page.goto(`${origin}/shell/?chat=target&skew=600000`)
  await openSettled('target')
  const requests = await take()

  assert.deepEqual(requests.filter(request => request.includes('previous')), [],
    'the restored chat the link replaced never mounts or reads')
  const detail = '/api/chats/target?limit=20&compact=1'
  const runtime = '/api/chats/target/runtime'
  // The startup readiness verdict is not recovery, so it re-reads nothing; the
  // one runtime read is the stream-open reconcile that follows the list read.
  assert.equal(count(requests, runtime), 1, 'no startup recovery runtime read')
  assert.ok(requests.indexOf('/api/chats') < requests.indexOf(runtime),
    'the runtime read is the stream-open reconcile')
  assert.equal(count(requests, '/api/chats/target/compact-progress'), 1)
  assert.equal(count(requests, '/api/apps/chat-artifacts/target'), 1)
  assert.equal(count(requests, '/api/ready'), 1, 'one startup readiness probe')
  assert.equal(count(requests, '/api/chats'), 1, 'one live list read: the stream-open barrier')
  // Activation reads the page; the stream-open reconcile's runtime read proves
  // that transcript current, so it does not read the page again.
  assert.equal(count(requests, detail), 1)
})

test('a drawer tap reads the chat it opens once', { skip }, async () => {
  await freshVisit('/shell/?chat=target')
  await openSettled('target')
  await button('Toggle navigation').click()
  await button('Chat other').waitFor()
  await settle({ quietMs: 500 })
  await take()
  await button('Chat other').click()
  await until(painted('other'))
  await until(requested('/api/chats/other/activity?limit=50'))
  await settle()
  const requests = await take()

  assert.deepEqual(requests.filter(request => request.startsWith('/api/chats/other')).sort(), [
    '/api/chats/other/activity?limit=50',
    '/api/chats/other/compact-progress',
    // Activation is the only reader of the first page.
    '/api/chats/other?limit=20&compact=1',
  ])
  assert.equal(count(requests, '/api/apps/chat-artifacts/other'), 1)
  assert.equal(count(requests, '/api/chats'), 0, 'opening a chat does not re-read the chat list')
  assert.deepEqual(requests.filter(request => request.includes('/chats/target')), [],
    'the chat left behind does not refresh')
})

// Two Builder panes, both chats running. Focusing the sibling's pane keeps the
// other pane's ChatView mounted but hidden: that retained owner must hold no
// stream, even through a network wake, while the painted sibling keeps one.
test('a hidden pane stays detached through a wake its painted sibling reconnects on', { skip }, async () => {
  const seeded = paneModel.moveTab(paneModel.setViewMode(paneModel.seedFromFlatTabs([
    { kind: 'chat', id: 'target' }, { kind: 'chat', id: 'other' },
  ]), 'panes'), 'chat:other', { root: true, edge: 'right' })
  const siblingPane = Object.values(seeded.panes).find(pane => pane.activeTabKey === 'chat:other').id
  const workspace = paneModel.serializeWorkspace(paneModel.focusPane(seeded, siblingPane))
  await freshVisit('/shell/?live=target,other', { desktop: true, init: [
    ([key, value]) => localStorage.setItem(key, value), [paneModel.STORAGE_KEY, workspace],
  ] })
  const streams = () => evaluate('window.chatOpen.streams()')
  const text = (chatId, content) => `[...document.querySelectorAll('[data-chat-surface="painted"][data-chat-id="${chatId}"]')]
    .some(surface => surface.textContent.includes(${JSON.stringify(content)}))`
  await until(`${text('target', 'target attachment 1')} && ${text('other', 'other attachment 1')}`)

  await page.locator(`[data-pane-strip="${siblingPane}"]`).getByRole('button', { name: 'Focus pane' }).click()
  await until(`!${painted('target')} && window.chatOpen.streams().target.open === 0`)
  const parked = await streams()
  assert.equal(parked.other.open, 1)

  // offline marks every socket stale, so online makes each runtime owner
  // reattach synchronously. The sibling painting its next attachment is the
  // wake's completion: the hidden owner would have requested before then.
  await evaluate(`window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online'))`)
  await until(text('other', `other attachment ${parked.other.requests + 1}`))
  const woken = await streams()
  assert.equal(woken.target.requests, parked.target.requests, 'the hidden pane does not reattach on wake')
  assert.equal(woken.target.open, 0)
  assert.equal(woken.other.requests, parked.other.requests + 1, 'the painted sibling reattaches once')
  assert.equal(woken.other.open, 1, 'the painted sibling stays connected')

  // Revealing the pane reattaches it, and it paints the newer catch-up.
  await page.getByRole('button', { name: 'Show all panes' }).click()
  await until(text('target', `target attachment ${parked.target.requests + 1}`))
  assert.deepEqual(await streams(), {
    target: { requests: parked.target.requests + 1, open: 1 },
    other: { requests: parked.other.requests + 1, open: 1 },
  })
})

test('Stop before first attachment still retires its identified hidden remount snapshot', { skip }, async () => {
  const seeded = paneModel.moveTab(paneModel.setViewMode(paneModel.seedFromFlatTabs([
    { kind: 'chat', id: 'target' }, { kind: 'chat', id: 'other' },
  ]), 'panes'), 'chat:other', { root: true, edge: 'right' })
  const panes = Object.values(seeded.panes)
  const targetPane = panes.find(pane => pane.activeTabKey === 'chat:target').id
  const siblingPane = panes.find(pane => pane.activeTabKey === 'chat:other').id
  const workspace = paneModel.serializeWorkspace(paneModel.focusPane(seeded, targetPane))
  await freshVisit('/shell/?live=target,other&delayedStop&lateStreamId', { desktop: true, init: [
    ([key, value]) => localStorage.setItem(key, value), [paneModel.STORAGE_KEY, workspace],
  ] })
  await until(`!!document.querySelector('[data-chat-surface="painted"][data-chat-id="target"]') &&
    window.chatOpen.streams().target.requests >= 1`)
  assert.equal(await evaluate(`document.body.textContent.includes('target attachment 1')`), false)
  await page.locator('[data-chat-surface="painted"][data-chat-id="target"]').getByRole('button', { name: 'Stop', exact: true }).click()
  await until(requested('POST /api/chat/stop'))
  await evaluate('window.chatOpen.releaseStream()')
  await until(`document.body.textContent.includes('target attachment 1')`)
  await page.locator(`[data-pane-strip="${siblingPane}"]`).getByRole('button', { name: 'Focus pane' }).click()
  const snapshot = 'chat-stream-items:v3:target'
  await until(`JSON.parse(sessionStorage.getItem('${snapshot}') || 'null')?.assistantMessageId === 'target-live'`)
  await evaluate('window.chatOpen.confirmStop()')
  await until(`!sessionStorage.getItem('${snapshot}')`)
})
