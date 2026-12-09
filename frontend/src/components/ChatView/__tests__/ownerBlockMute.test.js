// Mounted contract for muting the open question block: the questions stay as
// they are, only whether they need the owner changes. The real App runs in
// Chromium against the quiet-turn fake backend (ownerBlockQuiet.fixture.jsx).
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants, mkdir, readFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/ownerBlockQuiet.fixture.jsx'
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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted mute test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'owner-block-mute-vite-'))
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

async function withPage(viewport, mobile, query, run) {
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${origin}/shell/?chat=quiet${query}`)
    await page.waitForSelector('.owner-requests-row [data-request-id]', { timeout: 60000 })
    return await run(page)
  } finally { await context.close() }
}

const block = page => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
const muteButton = page => block(page).locator('.owner-requests__mute')
const mutedWord = page => block(page).locator('.owner-requests__set-aside')
// The drawer row's "Your input is needed" diamond for the fixture's chat.
const diamond = page => page.locator('.drawer__owner-input-dot:visible')
// What the owner sees of the block, apart from the mute control itself.
const blockFacts = page => block(page).evaluate(row => {
  const box = row.getBoundingClientRect()
  return {
    entries: [...row.querySelectorAll('[data-request-id]')].map(entry => ({
      id: entry.dataset.requestId, state: entry.dataset.state,
      text: entry.textContent, height: Math.round(entry.getBoundingClientRect().height),
    })),
    drafts: [...row.querySelectorAll('textarea')].map(area => area.value),
    picked: [...row.querySelectorAll('[aria-checked="true"]')].map(node => node.textContent),
    top: Math.round(box.top), height: Math.round(box.height),
  }
})

test('phone arrow yields to a visible final owner Submit, but returns for clipping and newer rows', { skip }, async () => {
  const [, viewport, mobile] = SIZES[0]
  await withPage(viewport, mobile, '&readable=1', async page => {
    const submit = block(page).locator('.owner-requests__foot .qcard__submit')
    const arrow = page.locator('.chat__jump-latest')
    await submit.waitFor()
    // Tail space makes this a genuine away-from-latest reading position
    // without adding a transcript message after the standing owner block.
    await page.evaluate(() => {
      const scroller = document.querySelector('.chat__scroll')
      const spacer = document.createElement('div')
      spacer.id = 'qa-tail-space'
      spacer.style.height = '900px'
      scroller.append(spacer)
    })
    await submit.evaluate(node => {
      const scroller = node.closest('.chat__scroll')
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -500, bubbles: true }))
      scroller.scrollTop += node.getBoundingClientRect().bottom
        - document.querySelector('.chat__foot').getBoundingClientRect().top + 40
    })
    const geometry = () => submit.evaluate(node => {
      const scroller = node.closest('.chat__scroll')
      const target = node.getBoundingClientRect()
      return { top: target.top, bottom: target.bottom,
        scrollTop: scroller.scrollTop, scrollHeight: scroller.scrollHeight,
        viewportTop: scroller.getBoundingClientRect().top,
        footTop: document.querySelector('.chat__foot').getBoundingClientRect().top }
    })
    const visible = await geometry()
    assert.ok(visible.top >= visible.viewportTop && visible.bottom < visible.footTop - 20,
      `Submit should fit above composer: ${JSON.stringify(visible)}`)
    assert.equal(await arrow.count(), 0, 'visible final Submit owns the phone footer')
    if (process.env.QA_SHOTS_DIR) {
      await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, 'phone-owner-submit-visible.png') })
    }

    await submit.evaluate(node => {
      const scroller = node.closest('.chat__scroll')
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -140, bubbles: true }))
      scroller.scrollTop -= 140
    })
    const clipped = await geometry()
    assert.ok(clipped.bottom > clipped.footTop, `Submit should be clipped: ${JSON.stringify(clipped)}`)
    await arrow.waitFor({ state: 'visible' })
    if (process.env.QA_SHOTS_DIR) {
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, 'phone-owner-submit-clipped.png') })
    }

    await submit.evaluate(node => {
      const scroller = node.closest('.chat__scroll')
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 140, bubbles: true }))
      scroller.scrollTop += 140
      const newer = document.createElement('li')
      newer.className = 'chat__msg'
      newer.textContent = 'Newer transcript row'
      node.closest('.chat__list').append(newer)
    })
    await arrow.waitFor({ state: 'visible' })
    if (process.env.QA_SHOTS_DIR) {
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, 'phone-owner-newer-row.png') })
    }
  })
})

for (const [device, viewport, mobile] of SIZES) {
  // Captures for the readability change: the same open block at rest, every
  // entry shape at once. Only written when QA_SHOTS_DIR is set.
  test(`readable open block capture (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&readable=1', async page => {
      const row = block(page)
      assert.equal(await row.locator('[data-request-id]').count(), 4)
      if (!process.env.QA_SHOTS_DIR) return
      // The served theme (QA_THEME_CSS, e.g. the output of theme.get_theme_css)
      // and the shell's fonts, which this harness page does not link itself.
      if (process.env.QA_THEME_CSS) await page.addStyleTag({ content: await readFile(process.env.QA_THEME_CSS, 'utf8') })
      // The shell's base stylesheet comes with main.jsx, which this page skips.
      await page.addStyleTag({ url: '/src/index.css?direct' })
      await page.addStyleTag({ url: '/vendor/fonts/mobius-fonts.css' })
      await page.addStyleTag({ content: 'body { background: var(--bg); }' })
      await page.evaluate(() => document.fonts?.ready)
      await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
      const prefix = process.env.QA_SHOTS_PREFIX || 'shot'
      // Where the chat opens (its end), then with the block's top in view.
      await page.waitForTimeout(300)
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${prefix}-end-${device}.png`) })
      await row.evaluate(node => {
        const scroller = node.closest('.chat__scroll')
        scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -600, bubbles: true }))
        scroller.scrollTop += node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 12
      })
      await page.waitForTimeout(300)
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${prefix}-top-${device}.png`) })
      // Muted, where the build has the control: the same block, the icon on.
      if (await muteButton(page).count()) {
        await row.evaluate(node => {
          const scroller = node.closest('.chat__scroll')
          scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 600, bubbles: true }))
          scroller.scrollTop = scroller.scrollHeight
        })
        await page.mouse.move(0, 0)
        await page.waitForTimeout(300)
        await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${prefix}-unmuted-${device}.png`) })
        await muteButton(page).click()
        await page.waitForFunction(() => document.querySelector('.owner-requests__mute')?.getAttribute('aria-pressed') === 'true')
        await page.mouse.move(0, 0)
        await page.waitForTimeout(300)
        await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${prefix}-muted-${device}.png`) })
      }
    })
  })

  test(`muting leaves the questions, picks and drafts exactly as they were, and unmutes (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&mixed=1&owner=1', async page => {
      const row = block(page)
      await row.locator('[data-request-id="r-tone"] textarea').fill('Warm but brief')
      await row.locator('[data-request-id="r-publish"] [role="radio"]').first().click()
      await row.locator('[data-request-id="r-tone"] textarea').evaluate(el => el.blur())
      const beforeMute = await blockFacts(page)
      assert.equal(await muteButton(page).getAttribute('aria-label'), 'Not now')
      assert.equal(await muteButton(page).textContent(), 'Not now')
      assert.equal(await muteButton(page).getAttribute('aria-pressed'), 'false')
      assert.equal(await mutedWord(page).count(), 0)
      await muteButton(page).click()
      await page.waitForFunction(() => document.querySelector('.owner-requests__mute')?.getAttribute('aria-pressed') === 'true')
      // One name; the state is aria-pressed and "Set aside · Undo".
      assert.equal(await muteButton(page).getAttribute('aria-label'), 'Not now')
      assert.equal(await mutedWord(page).textContent(), 'Set aside ·')
      assert.equal(await muteButton(page).textContent(), 'Undo')
      const calls = await page.evaluate(() => window.muteCalls)
      assert.deepEqual(calls, [{ muted: true, requests: [
        { request_id: 'r-tone', revision: 1 }, { request_id: 'r-publish', revision: 1 }] }])
      // Nothing about the questions changed: same entries, words, states,
      // picks, typed text, size and place; Submit is still the same button.
      assert.deepEqual(await blockFacts(page), beforeMute)
      assert.equal(await row.locator('.qcard__submit').isEnabled(), true)
      // No answer, nothing told to the agent: only the mute call was made.
      assert.equal(await page.evaluate(() => document.body.textContent.includes('Submitted')), false)

      await muteButton(page).click()
      await page.waitForFunction(() => document.querySelector('.owner-requests__mute')?.getAttribute('aria-pressed') === 'false')
      assert.equal(await mutedWord(page).count(), 0)
      assert.equal(await muteButton(page).textContent(), 'Not now')
      assert.deepEqual((await page.evaluate(() => window.muteCalls)).at(-1),
        { muted: false, requests: [{ request_id: 'r-tone', revision: 1 }, { request_id: 'r-publish', revision: 1 }] })
      assert.deepEqual(await blockFacts(page), beforeMute)
    })
  })
}

test('muting clears the drawer marker; a new question raises it again (desktop)', { skip }, async () => {
  const [, viewport, mobile] = SIZES[1]
  await withPage(viewport, mobile, '&owner=1', async page => {
    await diamond(page).first().waitFor({ timeout: 30000 })
    await muteButton(page).click()
    await page.waitForFunction(() => !document.querySelector('.drawer__owner-input-dot'))
    assert.equal(await block(page).locator('[data-request-id="r-tone"]').count(), 1, 'the question is still open here')
    // A turn runs and asks something new: when it ends, the new question
    // needs the owner again, and the block's control offers Mute again.
    await page.evaluate(() => { window.turn.start(); window.turn.text('Checked the links. '); window.turn.ask() })
    await page.waitForFunction(() => document.body.textContent.includes('Checked the links.'))
    await page.evaluate(() => window.turn.end())
    await page.waitForSelector('.owner-requests-row [data-request-id="r-publish"]')
    await diamond(page).first().waitFor({ timeout: 30000 })
    assert.equal(await muteButton(page).getAttribute('aria-pressed'), 'false')
  })
})

test('a reworded muted question needs the owner again (desktop)', { skip }, async () => {
  const [, viewport, mobile] = SIZES[1]
  await withPage(viewport, mobile, '&owner=1', async page => {
    await diamond(page).first().waitFor({ timeout: 30000 })
    await muteButton(page).click()
    await page.waitForFunction(() => !document.querySelector('.drawer__owner-input-dot'))
    await page.evaluate(() => { window.turn.start(); window.turn.text('Rewording. '); window.turn.revise() })
    await page.waitForFunction(() => document.body.textContent.includes('Rewording.'))
    await page.evaluate(() => window.turn.end())
    await page.waitForFunction(() => document.body.textContent.includes('and the announcement read?'))
    await diamond(page).first().waitFor({ timeout: 30000 })
    assert.equal(await muteButton(page).getAttribute('aria-pressed'), 'false')
  })
})

for (const [device, viewport, mobile] of SIZES) {
  // A secure input alone has nothing to submit: no foot appears for Mute, so
  // nothing can shrink when it is entered (R8).
  test(`a block with only a secure input keeps its look: no foot, no bell (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&secret=1&owner=1', async page => {
      const row = block(page)
      await row.locator('[data-request-id="r-secret"]').waitFor()
      assert.equal(await row.locator('.owner-requests__foot').count(), 0)
      assert.equal(await muteButton(page).count(), 0)
    })
  })

  test(`a failed mute says so and changes nothing (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&owner=1', async page => {
      await page.evaluate(() => { window.muteFails = true })
      const beforeMute = await blockFacts(page)
      await muteButton(page).click()
      await block(page).locator('.owner-requests__error', { hasText: 'Couldn’t set these aside. Try again.' }).waitFor()
      assert.equal(await muteButton(page).getAttribute('aria-pressed'), 'false')
      assert.deepEqual((await blockFacts(page)).entries, beforeMute.entries)
    })
  })
}

test('the "Question waiting" nudge is not shown for muted questions (phone)', { skip }, async () => {
  const [, viewport, mobile] = SIZES[0]
  await withPage(viewport, mobile, '&owner=1', async page => {
    const nudge = page.locator('.chat__question-nudge:visible', { hasText: 'Question waiting in chat' })
    const scrollAway = () => block(page).evaluate(node => {
      const scroller = node.closest('.chat__scroll')
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -3000, bubbles: true }))
      scroller.scrollTop = 0
    })
    const scrollBack = () => block(page).evaluate(node => {
      const scroller = node.closest('.chat__scroll')
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 3000, bubbles: true }))
      scroller.scrollTop = scroller.scrollHeight
    })
    await scrollAway()
    await nudge.waitFor({ timeout: 15000 })
    await scrollBack()
    await muteButton(page).click()
    await page.waitForFunction(() => document.querySelector('.owner-requests__mute')?.getAttribute('aria-pressed') === 'true')
    await scrollAway()
    await page.waitForTimeout(800)
    assert.equal(await nudge.count(), 0)
  })
})
