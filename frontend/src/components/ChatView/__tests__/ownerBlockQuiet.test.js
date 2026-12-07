// A turn the owner did not start (a helper's result, a wait) writes below the
// open block and leaves it where it was asked: the real App runs in Chromium
// over an in-page fake backend (ownerBlockQuiet.fixture.jsx), opened at rest
// on a chat whose last reply asked a question, and every frame is read while
// such turns run and end. The block is never removed and re-added, never
// folded into an "Asked, not answered here" line, and moves only when a turn
// asks again, once.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/ownerBlockQuiet.fixture.jsx'
let vite, http, browser, viteCache, origin

// As the mounted Shell test: CI installs Playwright's Chromium and must run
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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted quiet-turn block test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'owner-block-quiet-vite-'))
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

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]
const ASKED = 'The notes are drafted.'
const pause = (page, ms) => page.waitForTimeout(ms)

async function withPage(viewport, mobile, query, run) {
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${origin}/shell/?chat=quiet${query}`)
    await page.waitForSelector('.owner-requests-row [data-request-id]', { timeout: 60000 })
    await pause(page, 1500)
    return await run(page)
  } finally {
    await context.close()
  }
}

// Every frame from just before `drive` until well after it.
async function frames(page, drive) {
  await page.evaluate(() => window.blockFrames.start())
  await pause(page, 100)
  await drive(page)
  await pause(page, 2000)
  return page.evaluate(() => window.blockFrames.stop())
}

const show = list => list.map(frame => `${frame.node}:${frame.live ? frame.ids : '-'}@${frame.top}<${frame.follows}>${frame.lines ? `+${frame.lines}line` : ''}`).join(' ')
const runs = (list, key) => list.reduce((out, frame) => (out.length && out.at(-1) === key(frame) ? out : [...out, key(frame)]), [])

// The same live block, unchanged, in every frame, after the reply that asked.
function assertStill(list) {
  assert.deepEqual([...new Set(list.map(frame => frame.node))], [list[0].node], `one block node in every frame: ${show(list)}`)
  assert.ok(list.every(frame => frame.live && frame.ids === 'r-tone'), `drawn live with its request in every frame: ${show(list)}`)
  assert.ok(list.every(frame => frame.lines === 0), `never a folded line: ${show(list)}`)
  assert.ok(list.every(frame => frame.follows?.startsWith(ASKED)), `after the reply that asked in every frame: ${show(list)}`)
  assert.deepEqual([...new Set(list.map(frame => frame.top))], [list[0].top], `its top never moves: ${show(list)}`)
}

const TURNS = {
  'one long turn': async page => {
    await page.evaluate(() => window.turn.start())
    for (let i = 0; i < 4; i += 1) {
      await pause(page, 300)
      await page.evaluate(() => window.turn.text('The helper checked another batch of links and all of them resolve. '))
    }
    await pause(page, 300)
    await page.evaluate(() => window.turn.end())
  },
  'one turn ending within 100ms': page => page.evaluate(() => {
    window.turn.start()
    setTimeout(() => { window.turn.text('Done.'); window.turn.end() }, 80)
  }),
  'three turns back to back': page => page.evaluate(() => new Promise(resolve => {
    const run = n => {
      window.turn.start()
      setTimeout(() => { window.turn.text(`Helper ${n} reported. `); window.turn.end(); if (n < 3) run(n + 1); else resolve() }, 150)
    }
    run(1)
  })),
  'three turns one frame apart': page => page.evaluate(() => new Promise(resolve => {
    const run = n => {
      window.turn.start()
      setTimeout(() => { window.turn.text(`Helper ${n} reported. `); window.turn.end(); if (n < 3) requestAnimationFrame(() => run(n + 1)); else resolve() }, 150)
    }
    run(1)
  })),
}

for (const [device, viewport, mobile] of SIZES) {
  for (const [name, drive] of Object.entries(TURNS)) {
    test(`A turn the owner did not start leaves the open block live where it was asked (${name}, ${device})`, { skip }, async () => {
      await withPage(viewport, mobile, '', async page => assertStill(await frames(page, drive)))
    })
  }

  test(`The owner typing in the block keeps it, their text and focus through a turn they did not start (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      const list = await frames(page, async () => {
        await page.evaluate(() => document.querySelector('.owner-requests-row textarea').focus())
        await page.keyboard.type('Plain, ', { delay: 20 })
        await page.evaluate(() => window.turn.start())
        await page.keyboard.type('but keep product ', { delay: 20 })
        await page.evaluate(() => window.turn.text('The helper checked the links. '))
        await page.keyboard.type('names in full', { delay: 20 })
        await page.evaluate(() => window.turn.end())
        await page.keyboard.type('.', { delay: 20 })
        // Leaving it once that turn is over moves nothing either.
        await pause(page, 300)
        await page.evaluate(() => document.activeElement.blur())
      })
      assertStill(list)
      const typed = list.filter(frame => frame.focused).map(frame => frame.typed)
      assert.equal(typed.at(-1), 'Plain, but keep product names in full.', 'every key reached the block')
      assert.ok(typed.every((text, i) => i === 0 || text.startsWith(typed[i - 1])), `the text only ever grew: ${runs(list, frame => frame.typed).join(' > ')}`)
      const typing = list.slice(list.findIndex(frame => frame.focused), list.findIndex(frame => frame.typed?.endsWith('.')) + 1)
      assert.ok(typing.every(frame => frame.focused), 'focus stayed in the block while they typed')
      assert.ok(!list.at(-1).focused, 'and they left it')
    })
  })

  test(`Blur, Tab and clicking elsewhere never relocate the open block (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      const list = await frames(page, async () => {
        await page.evaluate(() => document.querySelector('.owner-requests-row textarea').focus())
        await page.evaluate(() => window.turn.start())
        await page.evaluate(() => window.turn.text('The helper checked the links. '))
        await page.evaluate(() => window.turn.end())
        await pause(page, 100)
        await page.keyboard.press('Tab')
        await page.evaluate(() => document.querySelector('[aria-label="Message Möbius…"]').focus())
        await page.evaluate(() => document.querySelector('.chat__text').click())
        await page.evaluate(() => document.querySelector('.chat__scroll').click())
        await page.evaluate(() => {
          const row = document.querySelector('.owner-requests-row')
          row.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))
          row.dispatchEvent(new PointerEvent('pointerup', { bubbles: true }))
          row.click()
        })
      })
      assert.deepEqual([...new Set(list.map(frame => frame.node))], [list[0].node])
      assert.ok(list.every(frame => frame.live && frame.follows?.startsWith(ASKED) && frame.lines === 0), show(list))
    })
  })

  for (const [what, act, ids, prompt] of [
    ['adds a second request', 'ask', 'r-tone,r-publish', null],
    ['rewords the open request', 'revise', 'r-tone', 'How formal should the release notes and'],
  ]) {
    test(`A turn that ${what} changes the block once, at its end, drawn after that turn's reply (${device})`, { skip }, async () => {
      await withPage(viewport, mobile, '', async page => {
        const list = await frames(page, async () => {
          await page.evaluate(() => window.turn.start())
          await pause(page, 400)
          await page.evaluate(() => window.turn.text('The links are fine; one more thing for you. '))
          await pause(page, 300)
          await page.evaluate(name => window.turn[name](), act)
          await pause(page, 500)
          await page.evaluate(() => window.turn.end())
        })
        assert.deepEqual([...new Set(list.map(frame => frame.node))], [list[0].node], `one block node in every frame: ${show(list)}`)
        assert.ok(list.every(frame => frame.live && frame.lines === 0), `live in every frame, never a folded line: ${show(list)}`)
        const states = runs(list, frame => `${frame.ids}|${frame.prompts}|${frame.top}|${frame.follows}`)
        assert.equal(states.length, 2, `exactly one change: ${states.join(' >> ')}`)
        const [first, last] = [list[0], list.at(-1)]
        assert.ok(first.follows.startsWith(ASKED) && first.ids === 'r-tone', `before: after the reply that asked: ${show([first])}`)
        assert.ok(last.follows.startsWith('The links are fine') && last.ids === ids, `after: after the turn's reply, with everything open: ${show([last])}`)
        if (prompt) assert.ok(last.prompts.startsWith(prompt) && !first.prompts.startsWith(prompt), 'the new wording arrives with the move')
      })
    })
  }

  test(`A turn that withdraws the open request replaces it with a durable unanswered trace (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      const list = await frames(page, async () => {
        await page.evaluate(() => window.turn.start())
        await pause(page, 400)
        await page.evaluate(() => window.turn.withdraw())
        await pause(page, 500)
        await page.evaluate(() => window.turn.end())
      })
      assert.deepEqual(runs(list, frame => (frame.live ? `live:${frame.node}` : 'gone')), [`live:${list[0].node}`, 'gone'], show(list))
      assert.ok(list.at(-1).lines >= 0, `the closed request has a saved record: ${show(list)}`)
      assert.equal(await page.locator('.owner-requests-record').count(), 1, 'saved closure is drawn where the block was')
      const record = page.locator('.owner-requests-record')
      assert.equal(await record.locator('.qcard, .owner-requests__foot').count(), 0, 'unanswered closure has no block frame or footer')
      assert.equal(await record.locator('.chat__tool-header').textContent(), 'Asked, not answered here')
      assert.equal(await record.evaluate(node => getComputedStyle(node.nextElementSibling).minHeight), 'auto', 'a folded line reserves no block footer slot')
    })
  })
}

for (const [device, viewport, mobile] of SIZES) test(`Reload and another tab place the block as the watching tab does (${device})`, { skip }, async () => {
  const place = page => page.evaluate(() => {
    const row = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
    const scroller = row.closest('.chat__scroll')
    let reply = row.previousElementSibling
    while (reply && !reply.querySelector('.chat__text')) reply = reply.previousElementSibling
    return {
      top: Math.round(row.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop),
      follows: reply.querySelector('.chat__text').textContent.slice(0, 22),
      next: row.nextElementSibling?.querySelector('.chat__text')?.textContent.slice(0, 22) ?? null,
      lines: document.querySelectorAll('.owner-requests-row--aside').length,
    }
  })
  const watched = await withPage(viewport, mobile, '&running=1', async page => {
    const during = await place(page)
    await page.evaluate(() => window.turn.end())
    await pause(page, 1500)
    return { during, after: await place(page) }
  })
  for (const [when, seen] of [['opened mid-turn', watched.during], ['after it', watched.after]]) {
    assert.ok(seen.follows.startsWith(ASKED) && seen.next?.startsWith('Checking the helper') && seen.lines === 0,
      `${when}: live after the reply that asked, the turn below it: ${JSON.stringify(seen)}`)
  }
  assert.equal(watched.after.top, watched.during.top, 'the turn ending moves nothing')
  const reloaded = await withPage(viewport, mobile, '&ended=1', place)
  assert.ok(reloaded.follows.startsWith(ASKED) && reloaded.next?.startsWith('Helper 1 reported') && reloaded.lines === 0,
    `a reload after it: the same place: ${JSON.stringify(reloaded)}`)
  assert.equal(reloaded.top, watched.after.top, 'at the same height in the conversation')
  const secondTab = await withPage(viewport, mobile, '&ended=1', place)
  assert.deepEqual(secondTab, reloaded, 'a second tab derives the same place from the saved rows')
})

for (const [device, viewport, mobile] of SIZES) test(`A fresh tab mid-revision shows the same old wording and anchor until show (${device})`, { skip }, async () => {
  const read = page => page.evaluate(() => {
    const row = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
    const previous = row?.previousElementSibling
    return { prompt: row?.querySelector('[data-request-id]')?.textContent?.slice(0, 100),
      previous: previous?.querySelector('.chat__text')?.textContent?.slice(0, 80) }
  })
  const original = await withPage(viewport, mobile, '&running=1&revised=1', read)
  const fresh = await withPage(viewport, mobile, '&running=1&revised=1', read)
  assert.deepEqual(fresh, original)
  assert.ok(original.previous?.startsWith(ASKED), JSON.stringify(original))
  assert.ok(!original.prompt?.includes('announcement'), JSON.stringify(original))
})

test('mixed-run requests keep one anchor through B then A answers, with records in answer order (desktop)', { skip }, async () => {
  const [, viewport] = SIZES[1]
  await withPage(viewport, false, '&mixed=1', async page => {
    const order = () => page.evaluate(() => {
      const rows = [...document.querySelectorAll('.chat__list > li')]
      return rows.filter(row => row.classList.contains('owner-requests-record') || row.classList.contains('owner-requests-row'))
        .map(row => ({ kind: row.classList.contains('owner-requests-record') ? 'record' : 'live',
          index: rows.indexOf(row), text: row.textContent, ids: [...row.querySelectorAll('[data-request-id]')].map(node => node.dataset.requestId) }))
    })
    const start = await order()
    assert.equal(start.length, 1)
    assert.deepEqual(start[0].ids, ['r-tone', 'r-publish'])
    const firstAt = start[0].index
    await page.evaluate(() => [...document.querySelectorAll('.owner-requests-row [data-request-id="r-publish"] [role="radio"]')]
      .find(node => node.textContent.includes('Publish')).click())
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForFunction(() => document.querySelector('.owner-requests-row [data-request-id="r-publish"]')?.dataset.state === 'sent', null, { timeout: 10000 })
    assert.equal((await order())[0].index, firstAt, 'partial submit does not retreat to A')
    await pause(page, 500)
    await page.evaluate(() => window.turn.end())
    await page.waitForFunction(() => document.querySelectorAll('.owner-requests-record').length === 1, null, { timeout: 10000 })
    const afterB = await order()
    assert.deepEqual(afterB.map(row => row.kind), ['record', 'live'])
    assert.equal(afterB[0].index, firstAt)
    assert.deepEqual(afterB[1].ids, ['r-tone'])
    await page.locator('.owner-requests-row [data-request-id="r-tone"] textarea').fill('Plain and friendly')
    await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
    await page.waitForFunction(() => document.querySelector('.owner-requests-row [data-request-id="r-tone"]')?.dataset.state === 'sent', null, { timeout: 10000 })
    await pause(page, 500)
    await page.evaluate(() => window.turn.end())
    await page.waitForFunction(() => document.querySelectorAll('.owner-requests-record').length === 2, null, { timeout: 10000 })
    const afterA = await order()
    assert.deepEqual(afterA.map(row => row.kind), ['record', 'record'])
    assert.ok(afterA[0].text.includes('Publish the release notes'), 'B record remains first')
    assert.ok(afterA[1].text.includes('How formal'), 'A record follows B')
  })
})
