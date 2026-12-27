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

async function open({ width, height = 360, theme = 'dark', waits = 0, helpers = 0, objective = '', queue = [], opening = false, ready = '.chat__waits', still = false, helperChats = false }) {
  const context = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1, reducedMotion: still ? 'reduce' : 'no-preference' })
  const page = await context.newPage()
  if (helperChats) await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({ json: route.request().url().includes('/helpers/')
    ? { status: 'running', provider: 'claude', blocks: [{ type: 'text', content: 'Reading the current screens.' }] } : {} }))
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/shell/?waits=${waits}&helpers=${helpers}&theme=${theme}&objective=${encodeURIComponent(objective)}${opening ? '&opening=1' : ''}&queue=${encodeURIComponent(JSON.stringify(queue))}`)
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
test('a helper conversation keeps its room with waits, a message or the Goal open', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: LONG }]
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const MESSAGE = 'button.queued__toggle'
  for (const [width, height, still] of [[390, 700], [390, 844], [1280, 800], [390, 700, true]]) {
    const { context, page } = await open({ width, height, still, waits: 2, helpers: 2, queue, helperChats: true })
    try {
      const press = async selector => { await page.locator(selector).first().click(); await settled(page) }
      const at = `${width}x${height}${still ? ', reduced motion' : ''}`
      const fold = page.locator('.chat__handoff-summary button').first()
      if (await fold.getAttribute('aria-expanded') === 'false') { await fold.click(); await settled(page) }
      const HELPER = '.chat__helper-list button.chat__subagent'
      const line = page.locator(HELPER).first()
      const waitRow = index => page.locator('.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *)').nth(index)
      const seen = () => page.evaluate(() => {
        const well = document.querySelector('.integrated-chat__well')?.getBoundingClientRect()
        const row = document.querySelector('.chat__helper-list button.chat__subagent')
        const box = row.getBoundingClientRect()
        const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
        return { preview: well ? well.height : 0, reach: row.contains(hit), waits: document.querySelector('.chat__waits').offsetHeight,
          rest: window.openChat.restingHeight(), card: document.querySelector('.chat__foot-handoffs').getBoundingClientRect().top, end: well?.bottom }
      })
      const closed = await seen()
      let most = 60
      // A fair share of the pane, or about as much as with nothing else open: a
      // row tapped then still shows a little of what it opens.
      const enough = async (when, share = 0.3, less = 24) => {
        const now = await seen()
        assert.ok(now.preview >= Math.min(most - less, height * share), `${at}, ${when}: the conversation shows (${now.preview}px)`)
        assert.ok(Math.abs(now.card - now.end) <= 1, `${at}, ${when}: it stands on the card`)
        assert.equal(now.rest, closed.rest, `${at}, ${when}: the chat keeps its room`)
        return now
      }
      // With nothing else open, the rows stay as they are.
      await press(HELPER)
      const alone = await enough('nothing else open', 0.3, 0)
      assert.equal(alone.waits, closed.waits)
      most = alone.preview
      await press(HELPER)
      await page.waitForFunction(() => !document.querySelector('.integrated-chat__well'))
      // The waits first, then the helper.
      for (const index of [0, 1]) { await waitRow(index).click(); await settled(page) }
      await press(MESSAGE)
      const grown = (await seen()).waits
      await line.scrollIntoViewIfNeeded()
      await press(HELPER)
      const after = await enough('a helper after two waits and a message')
      assert.ok(after.reach, `${at}: the row that closes it is in view`)
      await press(HELPER)
      await page.waitForFunction(() => !document.querySelector('.integrated-chat__well'))
      await settled(page)
      assert.ok(Math.abs((await seen()).waits - grown) <= 1, `${at}: the rows get their room back`)
      for (const index of [0, 1]) { await waitRow(index).click(); await settled(page) }
      await press(MESSAGE)
      // The helper first; what is tapped next stays under the pointer.
      await press(HELPER)
      for (const [name, row] of [['wait', waitRow(1)], ['message', page.locator(MESSAGE).first()], ['Goal', page.locator(GOAL)]]) {
        const { y } = await row.boundingBox()
        await row.click()
        await settled(page)
        assert.ok(Math.abs((await row.boundingBox()).y - y) <= 1, `${at}: the ${name} row stays put`)
        // With all of it open there is less to share.
        await enough(`a ${name} after the helper`, ...(name === 'Goal' ? [0.2, 80] : []))
      }
    } finally { await context.close() }
  }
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
    // The same message fits a wide screen.
    await page.setViewportSize({ width: 1280, height: 780 })
    await page.waitForFunction(() => !document.querySelectorAll('.queued__row')[1].querySelector('button.queued__toggle'))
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
