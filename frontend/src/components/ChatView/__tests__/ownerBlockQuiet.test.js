// Mounted shell contract for open owner requests across running and finished replies.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants, mkdir } from 'node:fs/promises'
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
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'), configLoader: 'runner',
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
const shot = async (page, name) => {
  if (!process.env.QA_SHOTS_DIR) return
  await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
  await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, name) })
}

async function withPage(viewport, mobile, query, run, preload = null) {
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    if (preload) await page.addInitScript(preload)
    await page.goto(`${origin}/shell/?chat=quiet${query}`)
    await page.waitForSelector('.owner-requests-row [data-request-id], .owner-requests-row--aside', { timeout: 60000 })
    return await run(page)
  } finally { await context.close() }
}

const live = page => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible [data-request-id]')
const trace = page => page.locator('.owner-requests-row--aside:visible')
const precedingReply = page => page.evaluate(() => {
  const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
    .find(node => node.checkVisibility({ checkVisibilityCSS: true }))
  if (!row) return null
  let previous = row.previousElementSibling
  while (previous && !previous.querySelector('.chat__text')) previous = previous.previousElementSibling
  return previous?.querySelector('.chat__text')?.textContent || null
})
// The block hears a blur on a zero-delay timer and only then arms its grace.
// Under the installed clock, run that timer before any jump: a jump that ran
// it would arm the grace from the jump's far side, so it would never expire.
const blurBlock = async page => {
  await page.evaluate(() => document.activeElement.blur())
  await page.clock.runFor(1)
}
const askedHeaders = page => page.evaluate(() => [...document.querySelectorAll('.chat__list')]
  .filter(list => list.checkVisibility({ checkVisibilityCSS: true }))
  .reduce((count, list) => count + (list.textContent.match(/Asked a question/g) || []).length, 0))

for (const [device, viewport, mobile] of SIZES) {
  test(`a blurred draft returns after a finished reply without blanking its text during delayed persistence (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&delayedEnd=1', async page => {
      await page.clock.install()
      const textarea = page.locator('.owner-requests-row textarea')
      await textarea.fill('Deep blue')
      await page.evaluate(() => window.turn.start())
      await page.evaluate(() => window.turn.text('The long check completed. '))
      await page.waitForFunction(() => document.body.textContent.includes('The long check completed.'))
      await blurBlock(page)
      await page.clock.fastForward(30001)
      await page.waitForFunction(() => !document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)'))
      await page.evaluate(() => {
        window.finishFrames = []
        window.finishFramesOn = true
        const tick = () => {
          if (!window.finishFramesOn) return
          const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
          const block = list?.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
          const reply = [...(list?.querySelectorAll('.chat__reply') || [])]
            .find(node => node.textContent.includes('The long check completed.'))
          window.finishFrames.push({ text: !!reply, block: !!block,
            after: !!block && !!reply && !!(reply.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING) })
          requestAnimationFrame(tick)
        }
        tick()
        window.turn.end()
      })
      await page.clock.runFor(1300)
      await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) textarea'))
      const frames = await page.evaluate(() => { window.finishFramesOn = false; return window.finishFrames })
      assert.ok(frames.length > 1)
      assert.ok(frames.every(frame => frame.text), 'the finished reply never vanishes before the compact refetch')
      assert.ok(frames.filter(frame => frame.block).every(frame => frame.after), 'the reopened block is after the new reply from its first frame')
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside) textarea').inputValue(), 'Deep blue')
    })
  })

  test(`a pinned partial answer gives its hidden same-origin approval a mark after first text (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&mixed=1&persist=1', async page => {
      const row = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
      await row.locator('[data-request-id="r-tone"] textarea').fill('Plain')
      await row.locator('[data-request-id="r-tone"] textarea').evaluate(el => el.blur())
      await row.locator('.qcard__submit').click()
      await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 1)
      assert.equal(await row.locator('[data-request-id="r-publish"]').count(), 0)
      assert.ok((await trace(page).allTextContents()).every(text => !text.includes('Publish')),
        'the invisible slot does not insert a new row before first text')
      await page.evaluate(() => window.turn.text('Answer accepted. '))
      await page.waitForFunction(() => document.body.textContent.includes('Answer accepted.'))
      await page.waitForFunction(() => [...document.querySelectorAll('.owner-requests__trace-list')]
        .some(node => node.textContent.includes('Publish')))
      assert.ok((await trace(page).allTextContents()).some(text => text.includes('Publish')),
        'the hidden approval gains its saved-origin prompt mark after first text')
    })
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`running agent hides an unanswered panel, finishing moves it after latest reply (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      assert.equal(await live(page).count(), 1)
      assert.match(await precedingReply(page), /^The notes are drafted/)
      await shot(page, `rest-${device}.png`)
      await page.evaluate(() => window.turn.start())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      assert.equal(await live(page).count(), 0, 'old actionable panel is hidden while agent works')
      await shot(page, `running-hidden-${device}.png`)
      assert.equal(await trace(page).locator('button').count(), 0, 'history has no disclosure arrow')
      assert.match(await trace(page).textContent(), /How formal should the release notes read\?/)
      assert.equal(await askedHeaders(page), 1, 'the saved activity header and prompt detail make one mark, not two')
      await page.evaluate(() => { window.turn.text('The helper checked the links. '); window.turn.end() })
      await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'))
      assert.equal(await trace(page).count(), 1, 'the asking reply retains its one saved-origin mark')
      assert.equal(await askedHeaders(page), 1, 'the next reply adds no second mark for the same question')
      assert.match(await precedingReply(page), /^The helper checked the links/)
    })
  })

  test(`focus keeps the same mounted panel and draft through a turn; blur grace permits re-entry (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.clock.install()
      const textarea = page.locator('.owner-requests-row textarea')
      await textarea.focus()
      await textarea.fill('Plain and friendly')
      await textarea.evaluate(el => { el.setSelectionRange(5, 5) })
      const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside)').elementHandle()
      await page.evaluate(() => window.turn.start())
      await page.evaluate(() => window.turn.text('Checking links. '))
      assert.equal(await live(page).count(), 1)
      assert.equal(await trace(page).count(), 0)
      assert.equal(await textarea.inputValue(), 'Plain and friendly')
      assert.deepEqual(await textarea.evaluate(el => [el.selectionStart, el.selectionEnd]), [5, 5], 'the caret is untouched')
      assert.equal(await page.evaluate(el => el.isConnected, row), true)
      await shot(page, `running-pinned-${device}.png`)
      await blurBlock(page)
      await page.clock.fastForward(29000)
      assert.equal(await live(page).count(), 1, 'grace keeps panel available')
      await textarea.focus()
      await page.clock.fastForward(2000)
      assert.equal(await live(page).count(), 1, 'refocus cancels expiry')
      assert.equal(await textarea.inputValue(), 'Plain and friendly')
      await blurBlock(page)
      await page.clock.fastForward(30001)
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      assert.equal(await live(page).count(), 0, 'expired grace hides panel until finish')
      await shot(page, `grace-expired-${device}.png`)
      await page.evaluate(() => window.turn.end())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'))
      assert.match(await precedingReply(page), /^Checking links/)
      assert.equal(await page.locator('.owner-requests-row textarea').inputValue(), 'Plain and friendly')
    })
  })

  test(`re-entry after a finished turn places open requests after that reply (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&ended=1', async page => {
      assert.equal(await live(page).count(), 1)
      assert.match(await precedingReply(page), /^Helper 1 reported/)
    })
  })

  test(`re-entry keeps the live request's draft but drops a removed request's draft (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&onlyPublish=1', async page => {
      assert.equal(await live(page).count(), 1)
      assert.equal(await page.locator('[data-request-id="r-publish"] textarea').inputValue(), 'Keep this draft')
      await page.waitForFunction(() => {
        const saved = JSON.parse(localStorage.getItem('qa-draft:quiet:owner-requests') || 'null')
        return saved?.drafts?.['r-publish'] && !saved?.drafts?.['r-tone']
      })
      assert.match(await page.getByRole('textbox', { name: 'Message Möbius…' }).textContent(), /Drop this draft/,
        'a request closed while away is rescued to the composer')
    }, () => localStorage.setItem('qa-draft:quiet:owner-requests', JSON.stringify({
      version: 1, drafts: {
        'r-publish': { revision: 1, text: 'Keep this draft', selected: [] },
        'r-tone': { revision: 1, text: 'Drop this draft', selected: [] },
      }, files: [],
    })))
  })

  test(`a turn that withdraws the open request leaves only a folded saved record (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.evaluate(() => window.turn.start())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      await page.evaluate(() => { window.turn.withdraw(); window.turn.end() })
      await page.waitForFunction(() => !document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)'))
      assert.equal(await page.locator('.owner-requests-record').count(), 0, 'unanswered closure has no answer card')
      assert.equal(await trace(page).count(), 1, 'one historical mark remains')
      assert.match(await trace(page).textContent(), /How formal should the release notes read\?/)
      assert.equal(await trace(page).locator('button').count(), 0, 'no disclosure arrow')
    })
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`reload at rest derives the latest reply and keeps the answer draft (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&ended=1', async page => {
      await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Keep after reload')
      await page.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Keep after reload'))
      await page.goto(`${origin}/shell/?chat=quiet&ended=1`)
      await page.waitForFunction(() => {
        const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
          .find(node => node.checkVisibility({ checkVisibilityCSS: true }))
        return row?.previousElementSibling?.textContent?.includes('Helper 1 reported')
      })
      assert.match(await precedingReply(page), /^Helper 1 reported/)
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep after reload')
    })
  })

  test(`reload during a run releases tab-local pin and restores the answer at finish (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
      await textarea.fill('Keep through run reload')
      await page.evaluate(() => document.activeElement.blur())
      await page.evaluate(() => window.turn.start())
      await page.goto(`${origin}/shell/?chat=quiet&running=1`)
      await trace(page).first().waitFor()
      assert.equal(await live(page).count(), 0, 'reload has no engagement pin')
      await page.evaluate(() => window.turn.end())
      await live(page).first().waitFor()
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep through run reload')
    })
  })

  test(`reload during grace releases the pin without losing the answer (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.clock.install()
      const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
      await textarea.focus()
      await textarea.fill('Keep through grace reload')
      await page.evaluate(() => window.turn.start())
      assert.equal(await live(page).count(), 1)
      await blurBlock(page)
      await page.clock.fastForward(10000)
      assert.equal(await live(page).count(), 1, 'grace had not expired before reload')
      await page.goto(`${origin}/shell/?chat=quiet&running=1`)
      await trace(page).first().waitFor()
      assert.equal(await live(page).count(), 0, 'reload does not restore a tab-local grace pin')
      await page.evaluate(() => window.turn.end())
      await live(page).first().waitFor()
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep through grace reload')
    })
  })
}

// Every frame of the visible list: whether the observed reply is drawn, the
// DOM order of the other tab's message, that reply and the open block, their
// document positions (top + scrollTop), and the scroll position.
const recordObservedEnd = (page, ownerText, replyText) => page.evaluate(([owner, prose]) => {
  window.observedFrames = []
  window.observedFramesOn = true
  const tick = () => {
    if (!window.observedFramesOn) return
    const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
    const scroller = list?.closest('.chat__scroll')
    const rows = [...(list?.children || [])]
    const at = predicate => rows.findIndex(predicate)
    const userAt = at(node => node.textContent.includes(owner))
    const replyAt = at(node => node.matches('.chat__reply') && node.textContent.includes(prose))
    const blockAt = at(node => node.matches('.owner-requests-row:not(.owner-requests-row--aside)') && node.querySelector('[data-request-id]'))
    const view = scroller?.getBoundingClientRect()
    const doc = i => (i < 0 || !view ? null : Math.round(rows[i].getBoundingClientRect().top - view.top + scroller.scrollTop))
    window.observedFrames.push({ t: Math.round(performance.now()), userAt, replyAt, blockAt,
      userDoc: doc(userAt), replyDoc: doc(replyAt), scrollTop: Math.round(scroller?.scrollTop ?? -1),
      bottom: scroller ? Math.round(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) : null })
    requestAnimationFrame(tick)
  }
  tick()
}, [ownerText, replyText])

const assertObservedEnd = (frames, label) => {
  const seen = frames.findIndex(frame => frame.replyAt >= 0)
  assert.ok(seen >= 0, `${label}: the observed reply was drawn`)
  const after = frames.slice(seen)
  const gone = after.find(frame => frame.replyAt < 0)
  assert.equal(gone, undefined, `${label}: the observed reply never disappears (${JSON.stringify(gone)})`)
  const early = frames.find(frame => frame.blockAt >= 0 && (frame.blockAt < frame.userAt || frame.blockAt < frame.replyAt))
  assert.equal(early, undefined, `${label}: the reopened block is never drawn above the new message or its reply (${JSON.stringify(early)})`)
  const userDocs = new Set(frames.filter(frame => frame.userAt >= 0).map(frame => frame.userDoc))
  assert.equal(userDocs.size, 1, `${label}: the other tab's message never moves in the document (${[...userDocs]})`)
  const replyDocs = new Set(after.map(frame => frame.replyDoc))
  assert.equal(replyDocs.size, 1, `${label}: the reply never moves in the document (${[...replyDocs]})`)
  const back = frames.findIndex((frame, i) => i > 0 && frame.scrollTop < frames[i - 1].scrollTop)
  assert.equal(back, -1, `${label}: a bottom-pinned view only follows down (${JSON.stringify(frames.slice(Math.max(0, back - 1), back + 1))})`)
}

for (const [device, viewport, mobile] of SIZES) {
  for (const [order, end] of [['done first', {}], ['run-finished read before done', { finishedFirst: true, doneAfter: 150 }]]) {
    test(`a turn another tab started keeps its observed reply through its end, ${order} (${device})`, { skip }, async () => {
      await withPage(viewport, mobile, '', async page => {
        // An earlier observed turn already promoted a reply in this tab.
        await page.evaluate(() => { window.turn.start('observed-1', 'From my phone: check the links.'); window.turn.text('Every link resolves. ') })
        await page.waitForFunction(() => document.body.textContent.includes('Every link resolves.'))
        await page.evaluate(() => window.turn.end())
        await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'))
        await page.waitForTimeout(400)
        const owner = 'From my laptop: which font fits the notes?'
        const prose = 'Inter is a solid choice for the notes.'
        await page.evaluate(text => window.turn.start('observed-2', text), owner)
        await page.waitForFunction(text => document.body.textContent.includes(text), owner)
        await page.evaluate(text => window.turn.text(text), prose)
        await page.waitForFunction(text => [...document.querySelectorAll('.chat__reply')].some(node => node.textContent.includes(text)), prose)
        // The owner follows the reply at the bottom, as the live check did.
        const box = await page.locator('.chat__scroll:visible').boundingBox()
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
        await page.mouse.wheel(0, -200)
        await page.waitForTimeout(300)
        await page.mouse.wheel(0, 5000)
        await page.waitForTimeout(600)
        assert.equal(await page.evaluate(() => {
          const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
          return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2
        }), true, 'the view is pinned at the bottom before the turn ends')
        await recordObservedEnd(page, owner, prose)
        await page.evaluate(options => window.turn.end(options), end)
        await page.waitForTimeout(1500)
        const frames = await page.evaluate(() => { window.observedFramesOn = false; return window.observedFrames })
        assertObservedEnd(frames, `${order}, ${device}`)
        const last = frames.at(-1)
        assert.ok(last.blockAt > last.replyAt && last.replyAt > last.userAt, 'the reopened block ends up after the observed reply')
      })
    })
  }
}

test('switching chats and back releases the old pin but keeps that chat’s answer (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row textarea')
    await textarea.focus()
    await textarea.fill('Keep after chat switch')
    await page.evaluate(() => window.turn.start())
    assert.equal(await live(page).count(), 1, 'focused block survives the start')
    await page.goto(`${origin}/shell/?chat=other`)
    await page.waitForURL(/chat=other/)
    await page.waitForFunction(() => !document.querySelector('.owner-requests-row'))
    await page.goto(`${origin}/shell/?chat=quiet&running=1`)
    await trace(page).waitFor()
    assert.equal(await live(page).count(), 0, 'the previous chat’s pin is gone')
    await page.evaluate(() => window.turn.end())
    await live(page).waitFor()
    assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep after chat switch')
  })
})

test('a question closed while another chat is open rescues its draft on return (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Use this as a message')
    await page.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Use this as a message'))
    await page.goto(`${origin}/shell/?chat=other`)
    await page.waitForURL(/chat=other/)
    await page.waitForFunction(() => !document.querySelector('.owner-requests-row'))
    const key = 'qa-draft:quiet:owner-requests'
    const saved = JSON.parse(await page.evaluate(name => localStorage.getItem(name), key))
    saved.files = [{ name: 'closed-brief.pdf', size: 5, mime_type: 'application/pdf', group: 'r-tone', status: 'done' }]
    await page.addInitScript(({ name, value }) => localStorage.setItem(name, value), { name: key, value: JSON.stringify(saved) })
    await page.goto(`${origin}/shell/?chat=quiet&onlyPublish=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    await page.waitForFunction(() => [...document.querySelectorAll('[role="textbox"]')]
      .some(el => el.textContent.includes('Use this as a message')))
    assert.match(await page.getByRole('textbox', { name: 'Message Möbius…' }).textContent(), /Use this as a message/)
    assert.match(await page.locator('.chat__attach-tray').first().textContent(), /closed-brief/)
  })
})

test('a second tab derives the same latest block and one original mark (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const first = await context.newPage()
    await first.goto(`${origin}/shell/?chat=quiet&ended=2`)
    await live(first).first().waitFor()
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Shared draft')
    await first.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Shared draft'))
    const second = await context.newPage()
    await second.goto(`${origin}/shell/?chat=quiet&ended=2`)
    await live(second).first().waitFor()
    assert.match(await precedingReply(first), /^Helper 2 reported/)
    assert.match(await precedingReply(second), /^Helper 2 reported/)
    assert.equal(await askedHeaders(first), 1)
    assert.equal(await askedHeaders(second), 1)
    assert.equal(await second.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Shared draft')
  } finally { await context.close() }
})

test('picks, typed text and completed answer files survive a run and reload (desktop)', { skip }, async () => {
  const draftKey = 'qa-draft:quiet:owner-requests'
  await withPage(SIZES[1][1], false, '&mixed=1', async page => {
    const saved = () => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
    await saved().first().waitFor()
    assert.equal(await saved().locator('[data-request-id="r-tone"] [role="radio"][aria-checked="true"]').count(), 1)
    assert.equal(await saved().locator('[data-request-id="r-publish"] textarea').inputValue(), 'Keep this text')
    assert.match(await saved().locator('[data-request-id="r-publish"]').textContent(), /PDFbrief/)
    await page.evaluate(() => window.turn.start())
    await trace(page).first().waitFor()
    assert.equal(await saved().count(), 0)
    await page.evaluate(() => window.turn.end())
    await saved().first().waitFor()
    await page.goto(`${origin}/shell/?chat=quiet&mixed=1&ended=1`)
    await saved().first().waitFor()
    assert.equal(await saved().locator('[data-request-id="r-tone"] [role="radio"][aria-checked="true"]').count(), 1)
    assert.equal(await saved().locator('[data-request-id="r-publish"] textarea').inputValue(), 'Keep this text')
    assert.match(await saved().locator('[data-request-id="r-publish"]').textContent(), /PDFbrief/)
    assert.equal(JSON.parse(await page.evaluate(key => localStorage.getItem(key), draftKey))?.files?.[0]?.name, 'brief.pdf')
  }, () => {
    const key = 'qa-draft:quiet:owner-requests'
    if (localStorage.getItem(key)) return
    localStorage.setItem(key, JSON.stringify({ version: 1,
      drafts: {
        'r-tone': { revision: 1, text: '', selected: ['0'] },
        'r-publish': { revision: 1, text: 'Keep this text', selected: [] },
      },
      files: [{ name: 'brief.pdf', size: 5, mime_type: 'application/pdf', group: 'r-publish', status: 'done' }],
    }))
  })
})

test('a later question joins a pinned block, then grace moves both to the latest reply (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.clock.install()
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible [data-request-id="r-tone"] textarea')
    await textarea.focus()
    await textarea.fill('Keep this draft')
    const original = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => { window.turn.start(); window.turn.text('Helper finished. '); window.turn.ask(); window.turn.end() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id="r-publish"]'))
    assert.equal(await original.evaluate(el => el.isConnected && el.contains(document.activeElement)), true)
    assert.match(await precedingReply(page), /^The notes are drafted/)
    assert.equal(await textarea.inputValue(), 'Keep this draft')
    await blurBlock(page)
    await page.clock.fastForward(30001)
    await page.waitForFunction(() => [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
      .some(row => row.previousElementSibling?.textContent?.includes('Helper finished.')))
    assert.match(await precedingReply(page), /^Helper finished/)
    assert.equal(await textarea.inputValue(), 'Keep this draft')
    assert.equal(await trace(page).count(), 1, 'only the older question leaves a mark at its asking reply')
  })
})

test('a revised question keeps a focused draft but requires an edit before Submit (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Casual')
    const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => { window.turn.start(); window.turn.revise(); window.turn.text('Revision settled. '); window.turn.end() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row .owner-requests__tag')?.textContent === 'Updated')
    assert.equal(await row.evaluate(el => el.isConnected && el.contains(document.activeElement)), true)
    assert.equal(await textarea.inputValue(), 'Casual')
    assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').isDisabled(), true)
    await textarea.fill('Casual for customers')
    assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').isEnabled(), true)
  })
})

const recordReply = page => page.evaluate(() => {
  const record = [...document.querySelectorAll('.owner-requests-record')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
  let before = record?.previousElementSibling
  while (before && !before.querySelector('.chat__text')) before = before.previousElementSibling
  return before?.querySelector('.chat__text')?.textContent || null
})

test('answer at latest reply B stays at B after reload and in a second tab (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const first = await context.newPage()
    await first.goto(`${origin}/shell/?chat=quiet&ended=1&persist=1`)
    await live(first).first().waitFor()
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Plain')
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await first.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    assert.equal(await first.evaluate(() => JSON.parse(localStorage.getItem('quiet-fixture-state')).messages.at(-1).owner_block_run_id), 'helper-activity-1')
    await first.goto(`${origin}/shell/?chat=quiet&ended=1&persist=1`)
    await first.locator('.owner-requests-record:visible').waitFor()
    assert.match(await recordReply(first), /^Helper 1 reported/)
    const second = await context.newPage()
    await second.goto(`${origin}/shell/?chat=quiet&ended=1&persist=1`)
    await second.locator('.owner-requests-record:visible').waitFor()
    assert.match(await recordReply(second), /^Helper 1 reported/)
  } finally { await context.close() }
})

test('the answered question’s origin mark stays fixed from Submit at B through first text (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&persist=1', async page => {
    const positions = () => page.evaluate(() => {
      const scroller = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')?.closest('.chat__scroll')
      const mark = document.querySelector('.owner-requests-row--aside')
      return { count: document.querySelectorAll('.owner-requests-row--aside').length,
        markTop: mark && scroller ? Math.round(mark.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
        scrollTop: scroller?.scrollTop ?? null }
    })
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Plain')
    const before = await positions()
    assert.equal(before.count, 1)
    await shot(page, 'held-origin-before-desktop.png')
    await page.evaluate(() => {
      window.heldOriginFrames = []
      window.heldOriginSampling = true
      const sample = () => {
        if (!window.heldOriginSampling) return
        const scroller = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')?.closest('.chat__scroll')
        const mark = document.querySelector('.owner-requests-row--aside')
        window.heldOriginFrames.push({ count: document.querySelectorAll('.owner-requests-row--aside').length,
          markTop: mark && scroller ? Math.round(mark.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
          scrollTop: scroller?.scrollTop ?? null,
          firstText: document.body.textContent.includes('Answer accepted.') })
        requestAnimationFrame(sample)
      }
      requestAnimationFrame(sample)
    })
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    assert.deepEqual(await positions(), before, 'acknowledgement keeps the origin mark and scroll in place')
    await shot(page, 'held-origin-thinking-desktop.png')
    await page.evaluate(() => window.turn.text('Answer accepted. '))
    await page.waitForFunction(() => document.body.textContent.includes('Answer accepted.'))
    await shot(page, 'held-origin-text-desktop.png')
    const frames = await page.evaluate(() => { window.heldOriginSampling = false; return window.heldOriginFrames })
    assert.ok(frames.some(frame => frame.firstText), 'the sampler reached first text')
    assert.ok(frames.filter(frame => !frame.firstText).every(frame => frame.count === before.count
      && frame.markTop === before.markTop && frame.scrollTop === before.scrollTop),
    'the mark and reader stay still in every frame before first text')
    assert.equal((await positions()).count, 1, 'first text still retains the original mark')
  })
})

test('answer while pinned at A stays at A after a later reply finishes (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&persist=1', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Plain')
    await page.evaluate(() => { window.turn.start(); window.turn.text('Later reply. '); window.turn.end() })
    assert.match(await precedingReply(page), /^The notes are drafted/)
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('quiet-fixture-state')).messages.at(-1).owner_block_run_id), 'a-ask')
    await page.goto(`${origin}/shell/?chat=quiet&persist=1`)
    await page.locator('.owner-requests-record:visible').waitFor()
    assert.match(await recordReply(page), /^The notes are drafted/)
  })
})

test('prepending older saved history does not move or remount a focused block (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Keep the caret')
    await textarea.evaluate(el => el.setSelectionRange(4, 4))
    const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => { window.turn.prepend(); window.turn.start(); window.turn.text('Later reply. '); window.turn.end() })
    await page.waitForFunction(() => document.body.textContent.includes('Earlier answer.'))
    assert.equal(await row.evaluate(el => el.isConnected && el.contains(document.activeElement)), true)
    assert.deepEqual(await textarea.evaluate(el => [el.selectionStart, el.selectionEnd]), [4, 4])
    assert.match(await precedingReply(page), /^The notes are drafted/)
  })
})

test('open file chooser owns the pin through a later reply and thirty seconds (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.clock.install()
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Keep this draft')
    const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => {
      const label = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) .qcard__attach')
      label.addEventListener('click', event => event.preventDefault(), { capture: true, once: true })
      label.click()
      document.activeElement?.blur()
    })
    await page.evaluate(() => window.turn.start())
    await page.waitForFunction(() => document.body.textContent.includes('Thinking'))
    await page.evaluate(() => { window.turn.text('Later reply. '); window.turn.end() })
    await page.waitForFunction(() => document.body.textContent.includes('Later reply.'))
    await page.clock.fastForward(31000)
    assert.equal(await row.evaluate(el => el.isConnected), true)
    assert.match(await precedingReply(page), /^The notes are drafted/)
    assert.equal(await page.evaluate(() => document.body.textContent.includes('Later reply.')), true)
    await page.evaluate(() => {
      document.querySelector('[data-owner-answer-files]').dispatchEvent(new Event('cancel'))
      document.activeElement?.blur()
      window.dispatchEvent(new Event('focus'))
    })
    await page.getByRole('textbox', { name: 'Message Möbius…' }).first().focus()
    await page.clock.runFor(2000)
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await page.clock.fastForward(31000)
    assert.match(await precedingReply(page), /^Later reply/)
  })
})

test('an older detached window does not show the open block at its false tail (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${origin}/shell/?chat=quiet&detached=1&running=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    assert.equal(await live(page).count(), 0)
    assert.equal(await trace(page).count(), 0, 'the asking reply is outside this loaded window')
  } finally { await context.close() }
})

test('an idle older history window never offers the active block at its false tail (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${origin}/shell/?chat=quiet&detached=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    assert.equal(await live(page).count(), 0)
    await shot(page, 'detached-idle-desktop.png')
  } finally { await context.close() }
})

test('a running detached window reentered after the run ends has no false-tail block (desktop)', { skip }, async () => {
  const context = await browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${origin}/shell/?chat=quiet&detached=1&running=1`)
    await page.getByRole('button', { name: 'Stop' }).waitFor()
    assert.equal(await live(page).count(), 0)
    await page.evaluate(() => window.turn.end())
    await page.goto(`${origin}/shell/?chat=quiet&detached=1&ended=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    assert.equal(await live(page).count(), 0)
  } finally { await context.close() }
})
