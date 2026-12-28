// The rows above the composer (Goal, helpers, waits, queued messages) in
// Chromium with the real components and CSS (footPanels.fixture.jsx). Each one
// opens upward: the row that was pressed stays under the pointer, so the same
// press closes it again. A list too tall for the foot scrolls above its row,
// which stays pinned and reachable. At phone and desktop widths, both themes.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/footPanels.fixture.jsx'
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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted foot panels test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'foot-panels-vite-'))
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

async function open({ width, height = 360, theme = 'dark', waits = 0, helpers = 0, objective = '', queue = [], opening = false, ready = '.chat__waits', still = false, helperChats = false, recovery = false, steps = false, touch = false, before = null }) {
  const context = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1, hasTouch: touch, reducedMotion: still ? 'reduce' : 'no-preference' })
  const page = await context.newPage()
  if (helperChats) await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({ json: route.request().url().includes('/helpers/')
    ? { status: 'running', provider: 'claude', blocks: [{ type: 'text', content: 'Reading the current screens.' }] } : {} }))
  await before?.(page)
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?waits=${waits}&helpers=${helpers}&theme=${theme}&objective=${encodeURIComponent(objective)}${opening ? '&opening=1' : ''}&queue=${encodeURIComponent(JSON.stringify(queue))}${recovery ? '&recovery=1' : ''}${steps ? '&steps=1' : ''}`)
  await page.waitForSelector(ready, { timeout: 60000 })
  return { context, page }
}

// Every movement in the foot has finished (a working helper's own never ends).
const settled = page => page.evaluate(() => Promise.all(document.getAnimations()
  .filter(a => Number.isFinite(a.effect.getComputedTiming().endTime)).map(a => a.finished.catch(() => {}))))

// Scroll the stack up so the open card's bottom has passed the stack's bottom
// by `past` px (its details then run under where its line would sit), and say
// what a press at the centre of `selector` reaches.
async function scrollAndProbe(page, selector, past = 40) {
  return page.evaluate(({ selector, past }) => {
    const stack = document.querySelector('.chat__foot .chat__waits')
    const card = document.querySelector('.chat__wait-card:has(> .chat__foot-rise)')
    stack.scrollTop += card.getBoundingClientRect().bottom - stack.getBoundingClientRect().bottom - past
    const target = document.querySelector(selector)
    const box = target.getBoundingClientRect()
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
    return {
      scrolled: stack.scrollTop,
      overflow: stack.scrollHeight - stack.clientHeight,
      stackBottom: stack.getBoundingClientRect().bottom,
      targetBottom: box.bottom,
      reaches: !!hit && target.contains(hit),
      hit: hit ? `${hit.tagName.toLowerCase()}.${String(hit.className)}` : null,
    }
  }, { selector, past })
}

// A finger pressed at `from`, moved by `dy` and lifted. Input.synthesizeScrollGesture
// scrolls nothing in headless Chromium.
async function swipe(page, from, dy) {
  const session = await page.context().newCDPSession(page)
  const touch = (type, touchPoints) => session.send('Input.dispatchTouchEvent', { type, touchPoints })
  await touch('touchStart', [from])
  for (let step = 1; step <= 10; step += 1) {
    await touch('touchMove', [{ x: from.x, y: from.y + dy * step / 10 }])
    await page.waitForTimeout(16)
  }
  await touch('touchEnd', [])
  await page.waitForTimeout(300)
}

const SIZES = [360, 390, 1280]
const THEMES = ['dark', 'light']

test('ungrouped stack: an open wait keeps its line pinned and reachable while its details scroll', { skip }, async () => {
  for (const width of SIZES) for (const theme of THEMES) {
    const { context, page } = await open({ width, theme, waits: 3 })
    try {
      assert.equal(await page.locator('.chat__handoff-summary').count(), 0, 'three waits stay ungrouped')
      await page.locator('.chat__wait-rows > .chat__wait-card .chat__wait-summary').last().click()
      await page.waitForSelector('.chat__wait-rows > .chat__wait-card:has(> .chat__foot-rise)')
      await settled(page)
      const probe = await scrollAndProbe(page, '.chat__wait-card:has(> .chat__foot-rise) > .chat__wait-line')
      const at = `${width}px ${theme}`
      assert.ok(probe.overflow > 0, `${at}: the stack scrolls`)
      assert.ok(Math.abs(probe.targetBottom - probe.stackBottom) <= 1, `${at}: the open line is pinned at the stack's bottom (${probe.targetBottom} vs ${probe.stackBottom})`)
      assert.ok(probe.reaches, `${at}: a press on the pinned line reaches it, not ${probe.hit}`)
    } finally { await context.close() }
  }
})

test('grouped list: the Handoffs summary stays pinned and its collapse control stays reachable', { skip }, async () => {
  for (const width of SIZES) for (const theme of THEMES) {
    const { context, page } = await open({ width, theme, waits: 4 })
    try {
      const summary = page.locator('.chat__handoff-summary .chat__wait-summary')
      if (await summary.getAttribute('aria-expanded') !== 'true') await summary.click()
      await page.waitForSelector('.chat__handoff-group .chat__wait-card')
      await page.locator('.chat__handoff-group .chat__wait-card .chat__wait-summary').first().click()
      await page.waitForSelector('.chat__handoff-group .chat__wait-card:has(> .chat__foot-rise)')
      await settled(page)
      const probe = await scrollAndProbe(page, '.chat__handoff-summary .chat__wait-summary')
      const at = `${width}px ${theme}`
      assert.ok(probe.overflow > 0, `${at}: the stack scrolls`)
      assert.ok(Math.abs(probe.targetBottom - probe.stackBottom) <= 1, `${at}: the summary is pinned at the stack's bottom`)
      assert.ok(probe.reaches, `${at}: a press on the summary reaches it, not ${probe.hit}`)
      await summary.click()
      assert.equal(await summary.getAttribute('aria-expanded'), 'false', `${at}: the summary collapses the list`)
    } finally { await context.close() }
  }
})

const LONG = 'Also update the changelog, and say that the rows above the message box open upward now.\n\nThen tell me what is left.'

test('every row opens upward and stays under the pointer, so the same press closes it', { skip }, async () => {
  const queue = [
    { cid: 'a', content: 'Check the dark theme too' }, { cid: 'b', content: LONG }, { cid: 'c', content: 'And the light one' },
  ]
  const WAIT = ['wait', '.chat__wait-rows > .chat__wait-card .chat__wait-summary']
  const SETUPS = [
    { stack: { waits: 2 }, rows: [WAIT] },
    { stack: { waits: 1, helpers: 12 }, rows: [
      ['Goal', '.chat__progress-rail .chat__progress-step--button'],
      ['helpers', '.chat__handoff-summary button'],
      ['queued message', 'button.queued__toggle'],
    ] },
  ]
  for (const width of [390, 1280]) for (const { stack, rows } of SETUPS) {
    const { context, page } = await open({ width, height: 780, ...stack, queue })
    try {
      await settled(page)
      const resting = () => page.evaluate(() => window.openChat.restingHeight())
      const top = () => page.locator('.chat__foot-handoffs').evaluate(el => el.getBoundingClientRect().top)
      for (const [name, selector] of rows) {
        const row = page.locator(selector).first()
        const box = await row.boundingBox()
        const closedTop = await top()
        const reserved = await resting()
        const press = () => page.mouse.click(box.x + box.width / 2, box.y + box.height / 2)
        await press()
        assert.equal((await row.boundingBox()).y, box.y, `${name} at ${width}px stays put as it opens`)
        assert.equal(await resting(), reserved, `${name} draws over the chat as it opens`)
        await settled(page)
        assert.equal(await row.getAttribute('aria-expanded'), 'true', `${name} opens`)
        assert.equal((await row.boundingBox()).y, box.y, `${name} at ${width}px stays put once open`)
        assert.ok(await top() < closedTop - 20, `${name} opens upward`)
        assert.equal(await resting(), reserved, `${name} draws over the chat once open`)
        await press()
        await page.waitForFunction(from => document.querySelector('.chat__foot-handoffs').getBoundingClientRect().top === from, closedTop)
        assert.equal(await row.getAttribute('aria-expanded'), 'false', `the same press closes ${name}`)
      }
      const list = page.locator('.queued__hdr')
      const { y } = await list.boundingBox()
      await list.click()
      await page.waitForFunction(() => !document.querySelector('.queued__row'))
      assert.equal((await list.boundingBox()).y, y, 'closing the queue leaves its line in place')
    } finally { await context.close() }
  }
})

// The chat reserves this much below its last message (useScrollMode).
test('the chat keeps the same room whatever is open, and gives the queue its own', { skip }, async () => {
  const queue = [{ cid: 'a', content: LONG }, { cid: 'b', content: 'And the light one' }]
  for (const [height, waits, helpers] of [[360, 4, 0], [780, 4, 0], [780, 0, 1]]) {
    const { context, page } = await open({ width: 390, height, waits, helpers, queue })
    try {
      const resting = () => page.evaluate(() => window.openChat.restingHeight())
      const reserved = await resting()
      assert.equal(reserved, await page.locator('.chat__foot').evaluate(foot => foot.offsetHeight), 'closed, it is the foot itself')
      for (const selector of [
        '.chat__progress-rail button[aria-expanded]', '.chat__handoff-summary button',
        '.chat__handoff-group .chat__wait-summary', '.chat__wait-command-toggle', 'button.queued__toggle',
      ]) {
        const row = page.locator(selector).first()
        if (helpers && !await row.count()) continue // one helper has no waits to open
        await row.click()
        await settled(page)
        assert.equal(await resting(), reserved, `${selector} open too, in a ${height}px window`)
      }
      await page.locator('.queued__hdr').click()
      await page.waitForFunction(() => !document.querySelector('.queued__row'))
      assert.ok(await resting() < reserved - 60, 'a closed queue gives its room back to the chat')
    } finally { await context.close() }
  }
})

// Chrome's scroll anchoring would hold the top of a scrolled list instead.
test('in a full list, scrolled or not, an opened row stays put and shows what it opened', { skip }, async () => {
  const queue = Array.from({ length: 14 }, (_, i) => ({ cid: `q${i}`, content: `${i + 1}. ${LONG}` }))
  const LISTS = [
    [{ waits: 9 }, '.chat__waits', '.chat__wait-summary'],
    [{ queue, ready: '.queued' }, '.queued__items', '.queued__toggle'],
  ]
  for (const width of [390, 1280]) for (const [holds, list, rows] of LISTS) for (const past of [0, 80]) {
    const { context, page } = await open({ width, height: 780, ...holds })
    try {
      if (holds.waits) {
        const summary = page.locator('.chat__handoff-summary button')
        if (await summary.count() && await summary.getAttribute('aria-expanded') === 'false') await summary.click()
      }
      await settled(page)
      const resting = () => page.evaluate(() => window.openChat.restingHeight())
      const listTop = () => page.locator(list).evaluate(el => el.getBoundingClientRect().top)
      await page.locator(list).evaluate((el, by) => { el.scrollTop = -by }, past)
      const [closedTop, reserved] = [await listTop(), await resting()]
      // The topmost row that is whole: what it opens has the least room.
      const row = page.locator(rows).nth(await page.evaluate(([l, r]) => {
        const top = document.querySelector(l).getBoundingClientRect().top
        return [...document.querySelectorAll(r)].findIndex(node => node.getBoundingClientRect().top >= top)
      }, [list, rows]))
      const box = await row.boundingBox()
      const at = `${list} at ${width}px, scrolled ${past}px`
      const press = () => page.mouse.click(box.x + box.width / 3, box.y + box.height / 2)
      await press()
      await settled(page)
      assert.equal(await row.getAttribute('aria-expanded'), 'true', at)
      assert.ok(Math.abs((await row.boundingBox()).y - box.y) < 1, `${at}: the row stays put`)
      const seen = await row.evaluate((node, l) => {
        const opened = node.closest('.queued__row, .chat__wait-card').querySelector('.chat__foot-rise').getBoundingClientRect()
        const { top } = document.querySelector(l).getBoundingClientRect()
        return Math.min(opened.height, opened.bottom - top)
      }, list)
      assert.ok(seen > 50, `${at}: shows what it opened (${seen}px)`)
      assert.equal(await resting(), reserved, `${at}: over the chat`)
      await press()
      await page.waitForFunction(([l, top]) => Math.abs(document.querySelector(l).getBoundingClientRect().top - top) < 1, [list, closedTop])
      assert.equal(await row.getAttribute('aria-expanded'), 'false', `${at}: the same press closes it`)
    } finally { await context.close() }
  }
})

test('opening a wait above an open one moves neither, and a closing line stays pinned', { skip }, async () => {
  for (const waits of [3, 9]) {
    const { context, page } = await open({ width: 390, height: 780, waits })
    try {
      const summary = page.locator('.chat__handoff-summary button')
      if (await summary.count() && await summary.getAttribute('aria-expanded') === 'false') await summary.click()
      await settled(page)
      const lines = page.locator('.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *)')
      const last = await lines.count() - 1
      const y = async index => Math.round((await lines.nth(index).boundingBox()).y)
      const lower = await y(last)
      await lines.nth(last).click()
      await settled(page)
      const upper = await y(last - 1)
      const box = await lines.nth(last - 1).boundingBox()
      const press = () => page.mouse.click(box.x + box.width / 3, box.y + box.height / 2)
      await press()
      await settled(page)
      assert.deepEqual([await y(last), await y(last - 1)], [lower, upper], `${waits} waits`)
      await press()
      await settled(page)
      assert.equal(await lines.nth(last - 1).getAttribute('aria-expanded'), 'false', 'the same press closes it')
    } finally { await context.close() }
  }
  const { context, page } = await open({ width: 390, height: 360, waits: 3 })
  try {
    await page.locator('.chat__wait-card .chat__wait-summary').last().click()
    await settled(page)
    const drop = await page.evaluate(async () => {
      const list = document.querySelector('.chat__waits')
      const line = [...document.querySelectorAll('.chat__wait-summary')].at(-1)
      list.scrollTop = -list.scrollHeight
      const past = () => line.getBoundingClientRect().bottom - list.getBoundingClientRect().bottom
      const before = past()
      line.click()
      let most = past()
      for (let i = 0; i < 6; i += 1) { await new Promise(requestAnimationFrame); most = Math.max(most, past()) }
      return { before, most }
    })
    assert.ok(drop.before <= 1 && drop.most <= 1, `a closing line stays in view (${JSON.stringify(drop)})`)
  } finally { await context.close() }
})

test('closing the lower of two open rows in a full, scrolled list keeps its line under the pointer', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 560, waits: 3 })
  try {
    const lines = page.locator('.chat__wait-card .chat__wait-summary')
    for (const [lower, upper] of [[2, 1], [2, 0], [1, 0]]) for (const share of [0.25, 0.75]) {
      for (const index of [lower, upper]) if (await lines.nth(index).getAttribute('aria-expanded') === 'false') await lines.nth(index).dispatchEvent('click')
      await settled(page)
      await page.locator('.chat__waits').evaluate((list, by) => { list.scrollTop = -(list.scrollHeight - list.clientHeight) * by }, share)
      const { y } = await lines.nth(lower).boundingBox()
      await lines.nth(lower).dispatchEvent('click')
      await page.waitForFunction(() => document.querySelectorAll('.chat__wait-card > .chat__foot-rise').length === 1)
      assert.ok(Math.abs((await lines.nth(lower).boundingBox()).y - y) <= 1, `rows ${lower} and ${upper} open, scrolled ${share}`)
      await lines.nth(upper).dispatchEvent('click')
      await page.waitForFunction(() => !document.querySelector('.chat__wait-card > .chat__foot-rise'))
    }
  } finally { await context.close() }
})

test('a Goal without a plan opens to its whole text over the chat', { skip }, async () => {
  const objective = 'Prepare the release, check every screen on a phone and on a desktop, and write down what changed for the people who use it. '.repeat(2).trim()
  const { context, page } = await open({ width: 390, height: 780, objective, ready: '.chat__progress-rail' })
  try {
    await settled(page)
    const row = page.locator('.chat__progress-rail button[aria-expanded]')
    const { y } = await row.boundingBox()
    const reserved = await page.evaluate(() => window.openChat.restingHeight())
    await row.click()
    await settled(page)
    assert.equal(await page.locator('.chat__progress-text').innerText(), objective)
    assert.equal((await row.boundingBox()).y, y)
    assert.equal(await page.evaluate(() => window.openChat.restingHeight()), reserved)
    await row.click()
    await page.waitForFunction(() => !document.querySelector('.chat__progress-text'))
  } finally { await context.close() }
})

test('a Goal text taller than its limit scrolls with the wheel', { skip }, async () => {
  const objective = Array.from({ length: 60 }, (_, i) => `Step ${i + 1} of a pasted brief.`).join('\n')
  const { context, page } = await open({ width: 390, height: 780, objective, ready: '.chat__progress-rail' })
  try {
    await page.locator('.chat__progress-rail button[aria-expanded]').click()
    await settled(page)
    const box = await page.locator('.chat__progress-text').boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.wheel(0, 120)
    await page.waitForFunction(() => document.querySelector('.chat__progress-text').scrollTop > 100, null, { timeout: 5000 })
  } finally { await context.close() }
})

test('however much is open, every row stays inside the chat and shows something', { skip }, async () => {
  const long = Array.from({ length: 15 }, (_, i) => `Line ${i + 1} of a long message.`).join('\n')
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: long }]
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const WAIT = '.chat__wait-card .chat__wait-summary >> nth=-1'
  const MESSAGE = 'button.queued__toggle'
  // The last two with reduced motion, which index.css turns into 1ms transitions.
  for (const [width, height, still] of [[390, 780], [390, 664], [390, 350], [1280, 720], [390, 664, true], [1280, 720, true]]) {
    for (const order of still ? [[WAIT, MESSAGE, GOAL]] : [[WAIT, MESSAGE, GOAL], [MESSAGE, WAIT, GOAL], [GOAL, MESSAGE, WAIT]]) {
      const { context, page } = await open({ width, height, still, waits: 2, queue })
      try {
        await settled(page)
        const reserved = await page.evaluate(() => window.openChat.restingHeight())
        for (const selector of order) {
          const row = page.locator(selector)
          const { y } = await row.boundingBox()
          await row.click()
          await settled(page)
          const at = `${selector} in ${order.indexOf(selector) + 1}. place at ${width}x${height}${still ? ', reduced motion' : ''}`
          assert.ok(Math.abs((await row.boundingBox()).y - y) < 1, `${at}: stays put`)
          const top = (await page.locator(GOAL).boundingBox()).y
          assert.ok(top >= 0, `${at}: the top row is on screen (${top})`)
          assert.equal(await page.evaluate(() => window.openChat.restingHeight()), reserved, `${at}: over the chat`)
        }
        const seen = await page.evaluate(() => [...document.querySelectorAll('.chat__foot-rise:not([data-reserved])')].map(region => {
          const box = region.getBoundingClientRect()
          const list = region.closest('.chat__waits, .queued__items')?.getBoundingClientRect()
          return Math.min(box.bottom, list?.bottom ?? Infinity) - Math.max(box.top, list?.top ?? 0)
        }))
        assert.equal(seen.length, 3)
        // With a phone's keyboard up, the closed rows alone nearly fill the chat.
        assert.ok(seen.every(px => px > (height < 400 ? 10 : 40)), `each shows what it opened at ${width}x${height} (${seen})`)
        // A shorter pane (a keyboard, a longer draft) takes the room back, and
        // the sizes settle: nothing keeps measuring and resizing the foot.
        if (height < 400) continue
        await page.setViewportSize({ width, height: height - 40 })
        await page.waitForFunction(goal => document.querySelector(goal).getBoundingClientRect().top >= 0, GOAL, { timeout: 5000 })
        assert.equal(await page.evaluate(async () => {
          const wait = ms => new Promise(resolve => setTimeout(resolve, ms))
          await wait(200)
          let writes = 0
          new MutationObserver(records => { writes += records.length }).observe(document.querySelector('.chat__foot'),
            { subtree: true, attributes: true, attributeFilter: ['style'] })
          await wait(150)
          return writes
        }), 0, 'the foot is at rest')
      } finally { await context.close() }
    }
  }
})

test('a row that takes room from an open one above moves it straight to its new place', { skip }, async () => {
  const long = Array.from({ length: 15 }, (_, i) => `Line ${i + 1} of a long message.`).join('\n')
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: long }]
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const WAIT = '.chat__wait-card .chat__wait-summary >> nth=-1'
  const MESSAGE = 'button.queued__toggle'
  const QUEUE = '.queued__hdr'
  for (const [width, height] of [[390, 664], [1280, 640]]) {
    for (const [first, last, closed] of [[[GOAL, WAIT], MESSAGE], [[GOAL, MESSAGE], WAIT], [[WAIT], MESSAGE], [[GOAL, WAIT], QUEUE, true]]) {
      const { context, page } = await open({ width, height, waits: 3, queue })
      try {
        await settled(page)
        const gone = () => page.waitForFunction(() => !document.querySelector('.queued__row'))
        if (closed) { await page.locator(QUEUE).click(); await gone() }
        for (const selector of first) { await page.locator(selector).click(); await settled(page) }
        for (const way of ['opens', 'closes']) {
          const row = await page.locator(last).elementHandle()
          const tops = await page.evaluate(async node => {
            const marks = [document.querySelector('.chat__progress-rail button[aria-expanded]'), ...document.querySelectorAll('.chat__wait-summary')]
            const now = () => marks.map(mark => mark.getBoundingClientRect().top)
            const seen = [now()]
            node.click()
            for (let i = 0; i < 40; i += 1) {
              await new Promise(requestAnimationFrame)
              await new Promise(resolve => setTimeout(resolve))
              seen.push(now())
            }
            return seen
          }, row)
          // No mark ever leaves the span between where it was and where it ends.
          for (const mark of tops[0].keys()) {
            const path = tops.map(frame => frame[mark])
            const [low, high] = [Math.min(path[0], path.at(-1)) - 2, Math.max(path[0], path.at(-1)) + 2]
            assert.ok(path.every(y => y >= low && y <= high), `${last} ${way} at ${width}x${height}, after ${first}: line ${mark} goes ${path.map(Math.round).join(' ')}`)
          }
        }
      } finally { await context.close() }
    }
  }
})

test('a browser without @property gives the rows the same sizes', { skip }, async () => {
  const queue = Array.from({ length: 14 }, (_, i) => ({ cid: `q${i}`, content: `${i + 1}. ${LONG}` }))
  const sizes = []
  for (const registered of [true, false]) {
    const { context, page } = await open({ width: 390, height: 780, waits: 3, queue })
    try {
      if (!registered) assert.equal(await page.evaluate(() => {
        let removed = 0
        for (const sheet of document.styleSheets) for (let i = sheet.cssRules.length - 1; i >= 0; i -= 1) {
          if (sheet.cssRules[i].name?.startsWith('--foot-')) { sheet.deleteRule(i); removed += 1 }
        }
        return removed
      }), 2)
      const measure = () => page.evaluate(() => [window.openChat.restingHeight(),
        ...[...document.querySelectorAll('.chat__foot, .chat__waits, .queued__items, .chat__goal-plan')].map(node => node.offsetHeight)])
      await settled(page)
      const seen = [await measure()]
      for (const selector of ['.chat__progress-rail button[aria-expanded]', '.chat__wait-card .chat__wait-summary >> nth=-1', 'button.queued__toggle >> nth=-1']) {
        await page.locator(selector).click()
        await settled(page)
        seen.push(await measure())
      }
      sizes.push(seen)
    } finally { await context.close() }
  }
  assert.deepEqual(sizes[1], sizes[0])
})

test('with reduced motion, closing the queue gives its room back in one step', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, still: true, ready: '.queued',
    queue: [{ cid: 'a', content: 'Check the dark theme too' }, { cid: 'b', content: LONG }] })
  try {
    await settled(page)
    const [first, last] = await page.evaluate(async () => {
      document.querySelector('.queued__hdr').click()
      while (document.querySelector('.queued__row')) await null
      const first = window.openChat.restingHeight()
      await new Promise(resolve => setTimeout(resolve, 100))
      return [first, window.openChat.restingHeight()]
    })
    assert.equal(first, last)
  } finally { await context.close() }
})

// A helper's conversation rises from the top edge of the card, whatever is open in it.
test('a helper conversation always has room, over the open rows, and moves nothing in the foot', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: LONG }]
  const HELPER = '.chat__helper-list button.chat__subagent'
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const MESSAGE = 'button.queued__toggle'
  for (const [width, height, still] of [[390, 420], [390, 700], [390, 844], [1280, 800], [390, 844, true]]) {
    const { context, page } = await open({ width, height, still, waits: 2, helpers: 2, queue, helperChats: true })
    try {
      const at = `${width}x${height}${still ? ', reduced motion' : ''}`
      const press = async row => { await row.click(); await settled(page) }
      const waitRow = index => page.locator('.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *)').nth(index)
      const line = page.locator(HELPER).first()
      const fold = page.locator('.chat__handoff-summary button').first()
      if (await fold.getAttribute('aria-expanded') === 'false') await press(fold)
      const places = () => page.evaluate(() => [...document.querySelectorAll('.chat__foot button, .chat__foot .chat__waits, .chat__foot .queued__items')]
        .map(node => { const box = node.getBoundingClientRect(); return [box.top, box.height] }))
      const seen = () => page.evaluate(selector => {
        const panel = document.querySelector('.integrated-chat').getBoundingClientRect()
        const reaches = node => {
          const box = node.getBoundingClientRect()
          return node.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2))
        }
        const close = document.querySelector('.integrated-chat__close')
        return { height: panel.height, top: panel.top, row: reaches(document.querySelector(selector)), close: !!close && reaches(close),
          composer: reaches(document.querySelector('[data-composer]')), rest: window.openChat.restingHeight() }
      }, HELPER)
      const gone = () => page.waitForFunction(() => !document.querySelector('.integrated-chat-layer'))
      const rest = await page.evaluate(() => window.openChat.restingHeight())
      for (const opened of [[], [waitRow(1)], [waitRow(1), waitRow(0), page.locator(MESSAGE).first(), page.locator(GOAL)]]) {
        const when = `${at}, ${opened.length} open`
        for (const row of opened) await press(row)
        await line.scrollIntoViewIfNeeded()
        const before = await places()
        await line.click()
        // From the first frame on: no row moves for it.
        for (let frame = 0; frame < 12; frame += 1) {
          assert.deepEqual(await places(), before, `${when}: nothing in the foot moves`)
          await page.evaluate(() => new Promise(requestAnimationFrame))
        }
        await settled(page)
        const now = await seen()
        assert.ok(now.top >= 0 && now.height >= height * 0.2, `${when}: the conversation shows (${now.height}px)`)
        assert.ok(now.row || now.close, `${when}: what closes it is in view`)
        assert.ok(now.composer, `${when}: the message box stays in use`)
        assert.equal(now.rest, rest, `${when}: the chat keeps its room`)
        if (now.close) await page.locator('.integrated-chat__close').click()
        else await line.click()
        await gone()
        await settled(page)
        assert.deepEqual(await places(), before, `${when}: every row is where it was`)
      }
      // In a short pane the rows may reach its top edge.
      await page.locator('[data-composer]').click()
      await page.waitForFunction(() => !document.querySelector('.chat__foot-rise:not([data-reserved])'))
      // Another row opens in place of the conversation, not under it.
      await press(fold)
      if (height > 500) for (const row of [waitRow(1), page.locator(MESSAGE).first(), page.locator(GOAL)]) {
        await press(line)
        // Clear of the line pinned below the list, or the click would scroll it.
        await row.evaluate(node => node.scrollIntoView({ block: 'center' }))
        const { y } = await row.boundingBox()
        const covered = await page.evaluate(top => top < document.querySelector('.integrated-chat').getBoundingClientRect().bottom, y)
        if (covered) { // It is under the conversation, which closes first.
          await page.locator('.integrated-chat__close').click()
          await gone()
          continue
        }
        await row.click()
        await gone()
        await settled(page)
        assert.ok(Math.abs((await row.boundingBox()).y - y) <= 1, `${at}: the row tapped next stays put`)
        assert.equal(await row.getAttribute('aria-expanded'), 'true')
        await press(row)
      }
    } finally { await context.close() }
  }
})

test('a conversation opened from the keyboard over its own row takes the focus, and gives it back', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 700, waits: 2, helpers: 2, queue: [{ cid: 'b', content: LONG }], helperChats: true })
  try {
    const fold = page.locator('.chat__handoff-summary button').first()
    if (await fold.getAttribute('aria-expanded') === 'false') await fold.click()
    for (const row of ['.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *) >> nth=1', '.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *) >> nth=0', 'button.queued__toggle', '.chat__progress-rail button[aria-expanded]']) await page.locator(row).click()
    await settled(page)
    const helper = page.locator('.chat__helper-list button.chat__subagent').first()
    await helper.focus()
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => document.activeElement.matches('.integrated-chat__close'), null, { timeout: 5000 })
    await settled(page)
    const visible = await page.evaluate(() => {
      const box = document.activeElement.getBoundingClientRect()
      return document.activeElement.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2))
    })
    assert.ok(visible, 'what has the focus is in view')
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => !document.querySelector('.integrated-chat-layer'))
    assert.ok(await helper.evaluate(node => node === document.activeElement), 'its row has the focus again')
  } finally { await context.close() }
})

// The conversation's code downloads after the chat's first paint. Until it is
// here a tap waits for it, and the tap that closes the row takes that back.
test('a conversation tapped before its code arrived opens when it does, unless tapped again', { skip }, async () => {
  let arrive
  const arrived = new Promise(resolve => { arrive = resolve })
  const { context, page } = await open({ width: 390, height: 700, helpers: 2, ready: '.chat__handoff-summary button', helperChats: true,
    before: page => page.route(url => url.pathname.endsWith('/HelperPreview.jsx'), async route => { await arrived; await route.continue() }) })
  try {
    await page.locator('.chat__handoff-summary button').click()
    const rows = page.locator('.chat__helper-list button.chat__subagent')
    await rows.first().click()
    await rows.first().click()
    await rows.nth(1).click()
    await rows.nth(1).click()
    await page.evaluate(() => {
      window.opened = 0
      new MutationObserver(() => { if (document.querySelector('.integrated-chat')) window.opened += 1 })
        .observe(document.body, { childList: true, subtree: true })
    })
    arrive()
    await page.waitForFunction(() => performance.getEntriesByType('resource').some(entry => entry.name.includes('/IntegratedChatPanel.jsx')), null, { timeout: 20000 })
    await page.waitForTimeout(300)
    assert.equal(await page.evaluate(() => window.opened), 0, 'the tap that closed it was the last word')
    await rows.first().click()
    await page.waitForSelector('.integrated-chat')
  } finally { await context.close() }
})

test('the jump to the latest message and the nudges stay on screen above open rows', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: LONG.repeat(4) }]
  const { context, page } = await open({ width: 390, height: 664, waits: 2, queue })
  try {
    for (const selector of ['.chat__wait-card .chat__wait-summary >> nth=-1', 'button.queued__toggle', '.chat__progress-rail button[aria-expanded]']) {
      await page.locator(selector).click()
      await settled(page)
    }
    const row = page.locator('button.queued__toggle')
    const { y } = await row.boundingBox()
    const top = () => page.locator('.chat__foot-handoffs').evaluate(el => el.getBoundingClientRect().top)
    const before = await top()
    await page.evaluate(() => window.openChat.nudge(true))
    await page.waitForFunction(() => document.querySelector('.chat__jump-latest').getBoundingClientRect().top >= 0, null, { timeout: 5000 })
    assert.ok(await page.evaluate(() => document.querySelector('.chat__jump-latest').getBoundingClientRect().top) < 24, 'with no room to spare')
    assert.equal((await row.boundingBox()).y, y)
    await page.evaluate(() => window.openChat.nudge(false))
    await page.waitForFunction(from => Math.abs(document.querySelector('.chat__foot-handoffs').getBoundingClientRect().top - from) < 1, before, { timeout: 5000 })
  } finally { await context.close() }
})

test('a chat out of sight with rows open is measured without an error, and fits when it is back', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 664, waits: 2 })
  try {
    await page.locator('.chat__wait-card .chat__wait-summary').last().click()
    await settled(page)
    const height = () => page.locator('.chat__waits').evaluate(list => list.offsetHeight)
    const before = await height()
    const hidden = await page.evaluate(() => {
      document.querySelector('.chat').style.display = 'none'
      return window.openChat.restingHeight()
    })
    assert.ok(!Number.isFinite(hidden), 'no height to publish')
    await page.evaluate(() => { document.querySelector('.chat').style.display = '' })
    assert.equal(await height(), before)
  } finally { await context.close() }
})

test('a closed queue lists only the message being edited, also while it closes', { skip }, async () => {
  const queue = ['a', 'b', 'c', 'd'].map(cid => ({ cid, content: `Message ${cid}` }))
  const { context, page } = await open({ width: 390, height: 780, queue, ready: '.queued' })
  try {
    const rows = page.locator('.queued__row')
    await page.locator('.queued__hdr').click()
    await page.waitForFunction(() => !document.querySelector('.queued__row'))
    await page.evaluate(() => window.openChat.edit('b'))
    await settled(page)
    assert.deepEqual(await rows.locator('.queued__text').allTextContents(), ['Message b'])
    const closing = await page.evaluate(() => {
      window.openChat.edit(null)
      return [...document.querySelectorAll('.queued__text')].map(node => node.textContent)
    })
    assert.deepEqual(closing, ['Message b'], 'the others do not appear on the way out')
    await page.waitForFunction(() => !document.querySelector('.queued__row'))
    await page.locator('.queued__hdr').click()
    assert.equal(await rows.count(), 4)
  } finally { await context.close() }
})

test('a message that fits its line again does not open by itself later', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, ready: '.queued',
    queue: [{ cid: 'a', content: 'Then check the dark theme on the phone too, please' }] })
  try {
    await page.locator('button.queued__toggle').click()
    await page.setViewportSize({ width: 1280, height: 780 })
    await page.waitForSelector('div.queued__toggle')
    await page.setViewportSize({ width: 390, height: 780 })
    assert.equal(await page.locator('button.queued__toggle').getAttribute('aria-expanded'), 'false')
  } finally { await context.close() }
})

test('a row pressed again before it finished opening ends closed', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, waits: 1 })
  try {
    await settled(page)
    const row = page.locator('.chat__progress-rail .chat__progress-step--button')
    await row.evaluate(async node => {
      node.click()
      await new Promise(resolve => setTimeout(resolve, 80))
      node.click()
    })
    await page.waitForFunction(() => !document.querySelector('.chat__goal-plan'))
    assert.equal(await row.getAttribute('aria-expanded'), 'false')
    assert.equal(await page.evaluate(() => document.getAnimations()
      .filter(a => a.constructor === Animation).length), 0, 'and leaves no animation behind')
  } finally { await context.close() }
})

test('any queued message its line cannot show whole opens to its full text and files', { skip }, async () => {
  const queue = [
    { cid: 'fits', content: 'Short one' },
    { cid: 'cut', content: 'Then check the dark theme on the phone too, please' },
    { cid: 'lines', content: LONG },
    { cid: 'files', content: 'Use this', attachments: [{ name: 'notes.pdf', size: 4000, mime_type: 'application/pdf' }] },
    { cid: 'both', content: LONG, attachments: [{ name: 'screen.png', size: 4000, mime_type: 'image/png' }] },
  ]
  const { context, page } = await open({ width: 390, height: 780, queue, ready: '.queued' })
  try {
    const row = index => page.locator('.queued__row').nth(index)
    assert.equal(await row(0).locator('button.queued__toggle').count(), 0, 'nothing more to show')
    for (const [index, text] of [[1, queue[1].content], [2, LONG]]) {
      await row(index).locator('button.queued__toggle').click()
      await settled(page)
      assert.equal(await row(index).locator('.queued__full-text').textContent(), text)
    }
    await row(3).locator('button.queued__toggle').click()
    assert.match(await row(3).locator('.queued__full').innerText(), /notes\.pdf/)
    assert.equal(await row(3).locator('.queued__full-text').count(), 0, 'text its line already shows is not repeated')
    await row(4).locator('button.queued__toggle').click()
    await settled(page)
    assert.ok(await row(4).locator('.queued__full').evaluate(node => node.querySelector('.chat__attachments').getBoundingClientRect().bottom <= node.querySelector('.queued__full-text').getBoundingClientRect().top),
      'files show above the text, as in the chat')
    // The same message fits a wide screen.
    await page.setViewportSize({ width: 1280, height: 780 })
    await page.waitForFunction(() => !document.querySelectorAll('.queued__row')[1].querySelector('button.queued__toggle'))
  } finally { await context.close() }
})

// About a phone's chat with its keyboard up, where an open message does not fit.
const SHORT = { width: 412, height: 448 }
const PARAGRAPH = 'When I tap outside it should close. Then the scroll should not show while it opens, and please none either with what the agent draws in the chat. Finally, can the condition that was met be green, because orange says that it needs my attention.'

test('a swipe over an opened message scrolls the queue to its start', { skip }, async () => {
  for (const extra of [0, 5]) {
    const queue = [{ cid: 'long', content: PARAGRAPH }, ...Array.from({ length: extra }, (_, index) => ({ cid: `m${index}`, content: `Message ${index}` }))]
    const { context, page } = await open({ ...SHORT, waits: 1, queue, touch: true })
    try {
      await settled(page)
      const list = page.locator('.queued__items')
      // A list that is itself too long is scrolled to the message first.
      await list.evaluate(node => { node.scrollTop = -node.scrollHeight })
      await page.locator('button.queued__toggle').first().click()
      await settled(page)
      const hidden = () => list.evaluate(node => node.getBoundingClientRect().top - node.querySelector('.queued__full-text').getBoundingClientRect().top)
      assert.ok(await hidden() > 0, `${extra}: the start of the message is out of view`)
      const box = await page.locator('.queued__full').evaluate(node => {
        const [text, items] = [node.getBoundingClientRect(), node.closest('.queued__items').getBoundingClientRect()]
        return { x: items.left + items.width / 2, y: (Math.max(text.top, items.top) + Math.min(text.bottom, items.bottom)) / 2 }
      })
      await swipe(page, box, 100)
      assert.ok(await hidden() <= 0, `${extra}: a swipe down brings the start into view (${await hidden()}px still hidden)`)
      assert.equal(await page.locator('button.queued__toggle').first().getAttribute('aria-expanded'), 'true', 'a swipe closes nothing')
    } finally { await context.close() }
  }
})

test('a tap elsewhere in the chat closes what the rows opened, and still does what it does', { skip }, async () => {
  const queue = [{ cid: 'a', content: PARAGRAPH }, { cid: 'b', content: LONG }]
  for (const [stack, sets] of [
    [{ waits: 1 }, [['goal'], ['wait'], ['message'], ['message', 'wait', 'goal']]],
    [{ helpers: 2 }, [['helpers'], ['message', 'helpers', 'goal']]],
  ]) {
    const { context, page } = await open({ width: 390, height: 900, ...stack, touch: true, queue })
    try {
      await settled(page)
      const rows = {
        goal: page.locator('.chat__progress-rail button[aria-expanded]'),
        helpers: page.locator('.chat__handoff-summary button'),
        wait: page.locator('.chat__wait-rows > .chat__wait-card .chat__wait-summary'),
        message: page.locator('button.queued__toggle').first(),
      }
      const isOpen = row => row.getAttribute('aria-expanded').then(value => value === 'true')
      const opened = () => page.locator('.chat__foot-rise:not([data-reserved])').count()
      const tops = () => Promise.all([...new Set(sets.flat())].map(async name => (await rows[name].boundingBox()).y))
      const resting = await tops()
      for (const names of sets) {
        for (const name of names) {
          await rows[name].click()
          await settled(page)
        }
        for (const name of names) assert.ok(await isOpen(rows[name]), `${name} stays open while another opens`)
        // Pressing inside, selecting text and scrolling the chat leave them open.
        // The card's own padding too, which lets a press through to the chat.
        for (const region of await page.locator('.chat__foot-rise:not([data-reserved])').all()) {
          const { x, y } = await region.boundingBox()
          await page.mouse.click(x + 2, y + 2)
        }
        await page.mouse.move(100, 20)
        await page.mouse.down()
        await page.mouse.move(180, 30, { steps: 3 })
        await page.mouse.up()
        await swipe(page, { x: 100, y: 60 }, -40)
        for (const name of names) assert.ok(await isOpen(rows[name]), `${name} stays open`)
        if (names[0] === 'wait') await page.touchscreen.tap(100, 4)
        else await page.mouse.click(100, 4)
        for (const name of names) assert.ok(!await isOpen(rows[name]), `a tap in the chat closes ${name}`)
        await page.waitForFunction(() => !document.querySelector('.chat__foot-rise:not([data-reserved])'))
        assert.deepEqual(await tops(), resting, `${names}: every row is back in its place`)
      }
      assert.ok(await page.locator('.queued__row').count(), 'the queue itself stays listed')
      // The message box is elsewhere too, and the tap still reaches it.
      await rows.goal.click()
      await settled(page)
      await page.locator('[data-composer]').evaluate(node => node.addEventListener('click', () => { window.reached = true }))
      await page.locator('[data-composer]').click()
      await page.waitForFunction(() => window.reached && !document.querySelector('.chat__foot-rise:not([data-reserved])'))
      assert.equal(await opened(), 0)
    } finally { await context.close() }
  }
})

test('a tap outside a helper conversation closes only the conversation', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, helpers: 2, waits: 1, helperChats: true })
  try {
    await settled(page)
    const list = page.locator('.chat__handoff-summary button')
    await list.click()
    await settled(page)
    await page.locator('.chat__helper-list button').first().click()
    await page.waitForSelector('.integrated-chat')
    await settled(page)
    await page.locator('[data-composer]').click()
    assert.equal(await page.locator('.integrated-chat').count(), 1, 'writing leaves the conversation open')
    await page.mouse.click(100, 20)
    await page.waitForFunction(() => !document.querySelector('.integrated-chat'))
    assert.equal(await list.getAttribute('aria-expanded'), 'true', 'its list stays open')
    await page.mouse.click(100, 20)
    await page.waitForFunction(() => !document.querySelector('.chat__foot-rise'))
  } finally { await context.close() }
})

test('what a row opens never draws a scrollbar', { skip }, async () => {
  const { context, page } = await open({ width: 1280, height: 420, waits: 3, objective: PARAGRAPH.repeat(5), queue: [{ cid: 'a', content: PARAGRAPH.repeat(5) }] })
  try {
    for (const row of ['button.queued__toggle', '.chat__wait-summary', '.chat__progress-rail button[aria-expanded]']) await page.locator(row).first().click()
    await settled(page)
    const bars = await page.evaluate(() => [...document.querySelectorAll('.chat__foot *')]
      .filter(node => node.scrollHeight > node.clientHeight + 1 && ['auto', 'scroll'].includes(getComputedStyle(node).overflowY))
      .map(node => [node.className, node.offsetWidth - node.clientWidth, getComputedStyle(node).scrollbarWidth]))
    assert.ok(bars.length >= 3, `the text, the waits and the message scroll: ${JSON.stringify(bars)}`)
    for (const [name, width, style] of bars) assert.deepEqual([width, style], [0, 'none'], `${name} shows none`)
  } finally { await context.close() }
})

test('what a chat holds when it opens is already still; what arrives later eases in', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, waits: 1, helpers: 1, opening: true,
    queue: [{ cid: 'saved', content: 'Queued before this chat opened' }], ready: '[data-fixture="waiting"]' })
  try {
    // One evaluate, so no frame is drawn between mounting and showing.
    const result = await page.evaluate(() => {
      const moving = () => document.querySelector('.chat__foot').getAnimations({ subtree: true })
        .filter(a => a.playState === 'running').map(a => a.effect.target.classList[0])
      const { openChat } = window
      openChat.mount()
      const mounting = moving()
      openChat.show()
      const shown = moving()
      const goal = getComputedStyle(document.querySelector('.chat__progress-rail'))
      const rest = [goal.opacity, new DOMMatrix(goal.transform).isIdentity]
      openChat.queue([])
      openChat.queue([{ cid: 'new', content: 'Queued in the open chat' }])
      return { mounting, shown, rest, later: moving() }
    })
    for (const row of ['chat__progress-rail', 'queued']) assert.ok(result.mounting.includes(row), `${row} has an entrance`)
    for (const row of ['chat__progress-rail', 'queued']) assert.ok(!result.shown.includes(row), `${row} is at rest once the text shows`)
    assert.ok(result.shown.includes('composer-plus__icon-drop'), 'the icon for an app that changed plays in full')
    assert.deepEqual(result.rest, ['1', true])
    assert.ok(result.later.includes('queued'), 'a message queued later still eases in')
  } finally { await context.close() }
})

// The colours drawn at these points, whatever layers make them.
async function drawn(page, points) {
  const png = (await page.screenshot()).toString('base64')
  return page.evaluate(async ({ png, points }) => {
    const image = new Image()
    image.src = `data:image/png;base64,${png}`
    await image.decode()
    const context = new OffscreenCanvas(image.width, image.height).getContext('2d')
    context.drawImage(image, 0, 0)
    return points.map(([x, y]) => [...context.getImageData(Math.round(x), Math.round(y), 1, 1).data].slice(0, 3).join())
  }, { png, points })
}

test('every row lights up the same way under a mouse, buttons included, up to the card edges', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Then check the phone' }, { cid: 'b', content: 'And publish it' }]
  const LIST = [
    ['Goal', '.chat__progress-step--clearable'],
    ['summary', '.chat__handoff-summary'],
    ['one helper', '.chat__helper-list .chat__subagent--openable'],
    ['wait', '.chat__wait-line'],
    ['queue', '.queued__bar'],
    ['queued message', '.queued__row'],
  ]
  // An open wait's line is pinned over its details.
  const PINNED = [['open wait', '.chat__wait-line']]
  // With "View recovery" beside its line, the whole card is the row.
  const RECOVERY = [['wait with an action', '.chat__wait-line']]
  const SHOWN = [
    [{ helpers: 2, waits: 2, queue, ready: '.chat__handoff-summary button' }, '.chat__handoff-summary button', LIST],
    [{ waits: 1 }, '.chat__wait-summary', PINNED],
    [{ recovery: true }, null, RECOVERY],
    [{ recovery: true }, '.chat__wait-summary', RECOVERY],
  ]
  for (const width of [1280, 390]) for (const card of ['rgb(20, 20, 20)', 'rgb(60, 60, 60)']) {
    const fills = []
    for (const [holds, opener, rows] of SHOWN) {
      const { context, page } = await open({ width, height: 700, ...holds })
      try {
        if (opener) await page.locator(opener).first().click()
        await page.evaluate(fill => {
          for (const el of document.querySelectorAll('.chat__progress-rail, .chat__wait-card, .queued')) el.style.backgroundColor = fill
        }, card)
        await settled(page)
        for (const [name, selector] of rows) {
          const row = page.locator(selector).first()
          const box = await row.boundingBox()
          const middle = box.y + box.height / 2
          // Just inside the row at either end, clear of text and buttons.
          const ends = [[box.x + 2, middle], [box.x + box.width - 2, middle]]
          await page.mouse.move(5, 5)
          await settled(page)
          const [rest] = await drawn(page, ends)
          for (const [on, x] of [['text', box.x + 60], ['end', box.x + box.width - 16]]) {
            await page.mouse.move(x, middle)
            await settled(page)
            const lit = await drawn(page, ends)
            const where = `${name}, pointer on its ${on}, ${width}px`
            assert.equal(lit[0], lit[1], `${where}: one fill from end to end`)
            assert.notEqual(lit[0], rest, `${where}: visibly lit`)
            fills.push(Number(lit[0].split(',')[0]))
          }
          // A helper's row sits inset in its card.
          if (!['one helper', 'wait with an action'].includes(name)) assert.deepEqual(await row.evaluate(el => {
            const line = el.getBoundingClientRect()
            const around = el.closest('.chat__progress-rail, .chat__wait-card, .queued').getBoundingClientRect()
            const border = el.classList.contains('chat__wait-card') ? 1 : 0
            return [Math.round(line.left - around.left) + border, Math.round(around.right - line.right) + border]
          }), [1, 1], `${name} at ${width}px reaches its card's border on both sides`)
        }
      } finally { await context.close() }
    }
    // One step apart is rounding between two ways of laying the same wash.
    assert.ok(Math.max(...fills) - Math.min(...fills) <= 1, `all rows wear one highlight: ${fills.join(' ')}`)
  }
})

test('a click anywhere on the lit Goal line opens it, and the line keeps clear of a build step below', { skip }, async () => {
  for (const width of [1280, 390]) for (const steps of [false, true]) {
    const { context, page } = await open({ width, height: 700, steps, ready: '.chat__progress-step--clearable' })
    try {
      const line = page.locator('.chat__progress-step--clearable')
      const toggle = line.locator('button[aria-expanded]')
      await settled(page)
      for (const [edge, at] of [['top', box => [box.x + 80, box.y + 1]], ['bottom', box => [box.x + 80, box.y + box.height - 2]], ['left', box => [box.x + 2, box.y + box.height / 2]]]) {
        const before = await toggle.getAttribute('aria-expanded')
        await page.mouse.click(...at(await line.boundingBox()))
        await settled(page)
        assert.notEqual(await toggle.getAttribute('aria-expanded'), before, `${edge} edge at ${width}px${steps ? ' above a step' : ''}`)
      }
      if (steps) {
        const [lineBox, step] = [await line.boundingBox(), await page.locator('.chat__progress-step').last().boundingBox()]
        assert.ok(step.y - (lineBox.y + lineBox.height) >= 2, 'the lit line leaves space above the step')
      }
    } finally { await context.close() }
  }
})
