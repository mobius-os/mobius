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

// Every frame of a drawer scroll pays for whatever is masked, frosted or moving
// on screen, so the open drawer leaves none of that around its list.
test('the open drawer scrolls its list with nothing blended or moving around it', { skip }, async () => {
  await freshVisit('/shell/?chat=target')
  await openSettled('target')
  // The line a working chat draws (ActivityLineHeader.jsx).
  await evaluate(`document.querySelector('[data-chat-surface="painted"] .chat__scroll').insertAdjacentHTML('beforeend',
    '<div class="chat__activity--running"><span class="chat__activity-label">Working<span class="chat__activity-label-sweep">Working</span></span></div>')`)
  const costs = () => evaluate(`(() => {
    const seen = [...document.querySelectorAll('.shell__content *')].filter(node => node.checkVisibility({ visibilityProperty: true, contentVisibilityAuto: true }))
    const list = document.querySelector('.drawer__scroll--navigation')
    const around = []
    for (let node = list; node; node = node.parentElement) around.push(node)
    return {
      sweeps: document.getAnimations().filter(animation => animation.animationName === 'chat-cadenced-mask' && animation.playState === 'running').length,
      frosted: seen.filter(node => getComputedStyle(node).backdropFilter !== 'none').length,
      masked: around.filter(node => { const style = getComputedStyle(node); return style.maskImage !== 'none' || style.filter !== 'none' }).length,
    }
  })()`)
  const closed = await costs()
  assert.ok(closed.sweeps > 0 && closed.frosted > 0, `a working chat on its own keeps its sweep and frost: ${JSON.stringify(closed)}`)

  await button('Toggle navigation').click()
  await button('Chat other').waitFor()
  assert.deepEqual(await costs(), { sweeps: 0, frosted: 0, masked: 0 })

  await page.keyboard.press('Escape')
  await until(`!document.querySelector('.drawer--open')`)
  assert.deepEqual(await costs(), closed, 'closing the drawer brings the sweep and the frost back')
})

test('a closed drawer is skipped by find once it has slid away, and reopens where its list was left', { skip }, async () => {
  await freshVisit('/shell/?chat=target')
  await openSettled('target')
  await page.setViewportSize({ width: 426, height: 340 })
  const find = () => evaluate(`(getSelection().removeAllRanges(), window.find('Chat previous', true, false, true))`)
  await button('Toggle navigation').click()
  await button('Chat previous').waitFor()
  assert.equal(await find(), true)
  const left = await evaluate(`(() => {
    const list = document.querySelector('.drawer__scroll--navigation')
    list.scrollTop = 40
    const frames = window.slide = []
    const drawer = document.querySelector('.drawer')
    const sample = () => {
      const right = drawer.getBoundingClientRect().right
      if (!drawer.matches('.drawer--open')) frames.push([right > 0, getComputedStyle(drawer).contentVisibility])
      if (right > 0 || frames.length < 5) requestAnimationFrame(sample)
    }
    sample()
    return list.scrollTop
  })()`)
  assert.ok(left > 0)
  await page.keyboard.press('Escape')
  await until(`getComputedStyle(document.querySelector('.drawer')).contentVisibility === 'hidden'`)
  assert.deepEqual((await evaluate('window.slide')).filter(([onScreen, content]) => onScreen && content !== 'visible'), [],
    'the drawer keeps its rows while it slides away')
  assert.equal(await find(), false)

  await button('Toggle navigation').click()
  await button('Chat previous').waitFor()
  assert.equal(await evaluate(`document.querySelector('.drawer__scroll--navigation').scrollTop`), left)
})

// A chat's rows are drawn hidden first, while its place is found.
test('the keyboard stays out of a chat that is not shown yet', { skip }, async () => {
  await freshVisit('/shell/?chat=target&asks', { init: [() => {
    const tries = window.tries = []
    new MutationObserver(() => {
      const control = document.querySelector('.chat__scroll[aria-hidden="true"] .chat__msg-branch')
      if (!control) return
      // The late focus() call first, then the Tab key, which stays blocked.
      if (tries.length) window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }))
      control.focus()
      tries.push({ took: document.activeElement === control, blocked: control.closest('.chat__scroll').inert })
    }).observe(document, { subtree: true, childList: true, attributes: true })
  }] })
  await openSettled('target')
  const tries = await evaluate('window.tries')
  assert.ok(tries.length > 1, `the chat was drawn hidden first: ${JSON.stringify(tries)}`)
  assert.deepEqual(tries, tries.map((_, i) => ({ took: false, blocked: i > 0 })))
  assert.equal(await evaluate(`(() => {
    const control = document.querySelector('[data-chat-surface="painted"] .chat__msg-branch')
    control.focus()
    return document.activeElement === control
  })()`), true, 'and the shown chat has it back')
})

// Leaves the painted chat for the app, then records every frame of Back: is
// the transcript what the owner sees, and does it hold its place?
async function goBackFromApp(chatId, whileAway = async () => {}) {
  await evaluate(`(() => {
    const surface = document.querySelector('[data-chat-surface="painted"][data-chat-id="${chatId}"]')
    window.left = { surface, top: surface.querySelector('.chat__scroll').scrollTop }
  })()`)
  await button('Toggle navigation').click()
  await button('Reader').first().click()
  await until(`!${painted(chatId)} && !!document.querySelector('.shell__app-view.shell__view--active')`)
  await settle({ quietMs: 500 })
  await whileAway()
  await evaluate(`(() => {
    const frames = window.left.frames = []
    const sample = () => {
      const view = document.querySelector('[data-chat-surface="painted"][data-chat-id="${chatId}"]')
      const seen = view && document.elementsFromPoint(innerWidth / 2, innerHeight / 2)[0]
      const message = view?.querySelector('.chat__msg')
      if (!view) frames.push('app')
      else if (!message || message.closest('.chat__scroll[aria-hidden="true"]') || !message.checkVisibility({ checkVisibilityCSS: true })
        || !view.contains(seen)) frames.push('blank')
      else if (Math.abs(view.querySelector('.chat__scroll').scrollTop - window.left.top) > 1) frames.push('moved')
      else frames.push('chat')
      window.left.raf = requestAnimationFrame(sample)
    }
    sample()
  })()`)
  await page.goBack()
  await until(painted(chatId))
  await sleep(600)
  return evaluate(`(cancelAnimationFrame(window.left.raf), {
    frames: [...new Set(window.left.frames)],
    kept: window.left.surface === document.querySelector('[data-chat-surface="painted"][data-chat-id="${chatId}"]'),
  })`)
}

for (const live of ['', '&live=target']) {
  test(`Back from an app shows the ${live ? 'running' : 'idle'} chat in its first frame`, { skip }, async () => {
    await freshVisit(`/shell/?chat=target&app-installed${live}`)
    await openSettled('target')
    const returned = await goBackFromApp('target', async () => {
      if (live) assert.equal((await evaluate('window.chatOpen.streams()')).target.open, 0,
        'the chat behind the app holds no stream')
    })
    assert.deepEqual(returned, { frames: ['app', 'chat'], kept: true })
    if (live) await until('window.chatOpen.streams().target.open === 1')
  })
}

test('Back to a reply still being written keeps it in place while the server is unreachable', { skip }, async () => {
  await freshVisit('/shell/?chat=target&app-installed&live=target&long')
  await openSettled('target')
  const attachment = `document.querySelector('[data-chat-surface="painted"]').textContent.includes('target attachment 1')`
  assert.equal(await evaluate(attachment), true)
  assert.deepEqual(
    await goBackFromApp('target', () => evaluate('window.chatOpen.loseServer()')),
    { frames: ['app', 'chat'], kept: true })
  assert.equal(await evaluate(attachment), true, 'the unsaved reply is still there')
})

test('Back to a scrolled-up chat keeps the reply it was writing when the saved copy that has it cannot be shown', { skip }, async () => {
  await freshVisit('/shell/?chat=target&app-installed&live=target&long')
  await openSettled('target')
  const attachment = `document.querySelector('[data-chat-surface="painted"]').textContent.includes('target attachment 1')`
  const scrollTop = `document.querySelector('[data-chat-surface="painted"] .chat__scroll').scrollTop`
  const tail = await evaluate(scrollTop)
  await page.mouse.move(200, 400)
  await page.mouse.wheel(0, -2500)
  await until(`${scrollTop} < ${tail} - 2400`)
  await sleep(600)
  // The turn ended while the app was open; the saved rows no longer reach the
  // reader's place, so the chat keeps its own, which lack the finished reply.
  assert.deepEqual(await goBackFromApp('target', () => evaluate(`window.chatOpen.keepLatestRows('target', 1, {
    running: false, run_status: 'completed', runtime_revision: 4 }); window.chatOpen.loseServer()`)),
  { frames: ['app', 'chat'], kept: true })
  assert.equal(await evaluate(attachment), true, 'the reply is still there')
})

test('Back to an unsent New Chat, which is not kept mounted, still opens behind the cover', { skip }, async () => {
  await freshVisit('/shell/?chat=target&app-installed')
  await openSettled('target')
  await button('Toggle navigation').click()
  await button('New chat').first().click()
  await until(`!!document.querySelector('[data-chat-surface="painted"]:not([data-chat-id="target"])')`)
  await sleep(500)
  const draft = await evaluate(`document.querySelector('[data-chat-surface="painted"]').dataset.chatId`)
  await button('Toggle navigation').click()
  await button('Reader').first().click()
  await until(`!document.querySelector('[data-chat-surface="painted"]')`)
  await sleep(300)
  assert.equal(await evaluate(`!!document.querySelector('[data-chat-world="standard"][data-chat-id="${draft}"]')`), false)
  await evaluate(`(() => {
    window.covered = false
    new MutationObserver(() => { if (document.querySelector('.shell__app-view--held')) window.covered = true })
      .observe(document.body, { subtree: true, attributes: true, attributeFilter: ['class'] })
  })()`)
  await page.goBack()
  await until(painted(draft))
  await until(`!document.querySelector('.shell__app-view--held')`)
  assert.equal(await evaluate('window.covered'), true)
})

test('Back from an app keeps a reader who scrolled up exactly where they were', { skip }, async () => {
  await freshVisit('/shell/?chat=target&app-installed&long')
  await openSettled('target')
  const scrollTop = () => evaluate(
    `document.querySelector('[data-chat-surface="painted"] .chat__scroll').scrollTop`)
  const tail = await scrollTop()
  await page.mouse.move(200, 400)
  await page.mouse.wheel(0, -730)
  await until(`document.querySelector('[data-chat-surface="painted"] .chat__scroll').scrollTop < ${tail} - 600`)
  await sleep(600)
  assert.deepEqual(await goBackFromApp('target'), { frames: ['app', 'chat'], kept: true })

  // Up in an earlier reply, which the saved copy no longer reaches, with
  // nothing to read it back from.
  await page.mouse.wheel(0, -2500)
  await until(`document.querySelector('[data-chat-surface="painted"] .chat__scroll').scrollTop < ${tail} - 2500`)
  await sleep(600)
  assert.deepEqual(await goBackFromApp('target', () => evaluate(
    `window.chatOpen.keepLatestRows('target', 1); window.chatOpen.loseServer()`)),
  { frames: ['app', 'chat'], kept: true }, 'the rows still on screen stay')
})

test('Back from an app shows the chat in its first frame in Builder too', { skip }, async () => {
  const workspace = paneModel.serializeWorkspace(paneModel.setViewMode(
    paneModel.seedFromFlatTabs([{ kind: 'chat', id: 'target' }]), 'panes'))
  await freshVisit('/shell/?app-installed', { init: [
    ([key, value]) => localStorage.setItem(key, value), [paneModel.STORAGE_KEY, workspace],
  ] })
  await openSettled('target')
  assert.deepEqual(await goBackFromApp('target'), { frames: ['app', 'chat'], kept: true })
})

// A question off screen is pointed at from above the message box. A chat that
// is itself off screen says nothing about where its question is.
test('Back to a chat with a question in view never points at it as if it were out of view', { skip }, async () => {
  await freshVisit('/shell/?chat=target&app-installed&asks')
  await openSettled('target')
  await until(`document.querySelector('[data-chat-surface="painted"]').textContent.includes('Which color?')`)
  assert.deepEqual(await goBackFromApp('target', () => evaluate(`(() => {
    const cues = window.cues = []
    const sample = () => {
      cues.push(!!document.querySelector('[data-chat-id="target"] .chat__question-nudge'))
      requestAnimationFrame(sample)
    }
    sample()
  })()`)), { frames: ['app', 'chat'], kept: true })
  assert.equal(await evaluate('window.cues.includes(true)'), false)
})

// A chat kept behind the app is out of sight, so nothing it had open may hold
// the shell: a panel makes the header and the drawer inert while it is up.
for (const opened of ['Chat summary', 'What the agent knows', 'Chat options']) {
  test(`Back to an app with ${opened} open closes it, and the drawer still opens`, { skip }, async () => {
    await freshVisit('/shell/?chat=target&app-installed')
    await openSettled('target')
    const app = `!${painted('target')} && !!document.querySelector('.shell__app-view.shell__view--active')`
    await button('Toggle navigation').click()
    await button('Reader').first().click()
    await until(app)
    await button('Toggle navigation').click()
    await button('Chat target').click()
    await until(painted('target'))
    await settle({ quietMs: 500 })

    await page.locator('[data-chat-surface="painted"] .chat__brain-usage').click()
    const menu = page.locator('.composer-popover')
    await menu.waitFor()
    const panel = page.locator('.chat [aria-modal="true"]')
    if (opened !== 'Chat options') {
      await menu.getByText(opened, { exact: true }).click()
      await panel.waitFor()
    }
    await page.goBack()
    await until(app)
    assert.equal(await menu.count() + await panel.count(), 0)
    assert.equal(await page.locator('[data-chat-world="standard"][data-chat-id="target"]').count(), 1, 'the chat is kept')
    await button('Toggle navigation').click({ timeout: 5000 })
    await button('Chat target').waitFor({ timeout: 5000 })
  })
}

test('a picture left open when an app replaces its chat closes, and Back shows the chat', { skip }, async () => {
  await freshVisit('/shell/?chat=target&app-installed&pictures', { desktop: true })
  await openSettled('target')
  await page.locator('[data-chat-surface="painted"] .chat__msg img').first().click()
  const viewer = page.locator('.lightbox-overlay')
  await viewer.waitFor()
  await button('Reader').first().click()
  await until(`!${painted('target')}`)
  await viewer.waitFor({ state: 'detached', timeout: 5000 })
  await page.goBack()
  await until(painted('target'))
  await sleep(300)
  assert.equal(await viewer.count(), 0)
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
