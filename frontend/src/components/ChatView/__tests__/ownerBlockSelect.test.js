// Mounted contract for picking an answer in the open question block: a chosen
// answer reads bolder without moving (ink, not width, as the drawer marks its
// current row), and a tap on a phone changes nothing but the pick, in one
// frame: no press dip, no transient background, no remount, no size change.
// The real App runs in Chromium against the quiet-turn fake backend
// (ownerBlockQuiet.fixture.jsx), in the dark theme.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants, mkdir } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/ownerBlockQuiet.fixture.jsx'
// Its `?oldMark=1` opens with the line a block left for a question asked at
// an earlier reply and never shown there.
const SUBMIT_FIXTURE = '/src/components/ChatView/__tests__/ownerBlockSubmit.fixture.jsx'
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
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted selection test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'owner-block-select-vite-'))
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'), configLoader: 'runner',
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  http = createHttpServer(async (req, res) => {
    if (req.url.startsWith('/shell/')) {
      res.writeHead(200, { 'Content-Type': 'text/html' })
      res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="${req.url.includes('chat=asks') ? SUBMIT_FIXTURE : FIXTURE}"></script></body></html>`))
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

// A dark theme as the server serves one, and the shell's base stylesheet and
// fonts, which this harness page does not link itself.
const DARK = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-dim: rgba(139, 108, 247, .14); }
  body { background: var(--bg); }`

async function withPage({ viewport, mobile, scale = 1, query = 'chat=quiet&readable=1' }, run) {
  const context = await browser.newContext({ viewport, deviceScaleFactor: scale, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${origin}/shell/?${query}`)
    await page.waitForSelector('.owner-requests-row [data-request-id]', { timeout: 60000 })
    await page.addStyleTag({ url: '/src/index.css?direct' })
    await page.addStyleTag({ url: '/vendor/fonts/mobius-fonts.css' })
    await page.addStyleTag({ content: DARK })
    await page.evaluate(() => document.fonts?.ready)
    await page.waitForTimeout(200)
    return await run(page)
  } finally { await context.close() }
}

const block = page => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
const option = (page, id, index) => block(page).locator(`[data-request-id="${id}"] .qcard__opt`).nth(index)

// Every answer row of the block: its row box, its label box and ink.
const rowFacts = page => block(page).evaluate(row => [...row.querySelectorAll('.qcard__opt, .owner-requests__own')].map(node => {
  const label = node.querySelector('.qcard__opt-label, textarea')
  const box = node.getBoundingClientRect()
  const text = label.getBoundingClientRect()
  return {
    entry: node.closest('[data-request-id]').dataset.requestId,
    on: node.matches('.qcard__opt--on, .owner-requests__own--on'),
    height: box.height, top: box.top - row.getBoundingClientRect().top,
    labelWidth: text.width, labelHeight: text.height,
    stroke: getComputedStyle(label).webkitTextStrokeWidth,
  }
}))

const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]

for (const [device, viewport, mobile] of SIZES) {
  test(`a chosen answer reads bolder without moving (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async page => {
      const at = async (id, index) => {
        const target = option(page, id, index)
        await target.scrollIntoViewIfNeeded()
        const before = await rowFacts(page)
        await (mobile ? target.locator('.qcard__opt-label').tap() : target.locator('.qcard__opt-label').click())
        await page.waitForFunction(([entry, n]) => document.querySelectorAll(`[data-request-id="${entry}"] .qcard__opt`)[n]
          ?.classList.contains('qcard__opt--on'), [id, index])
        const after = await rowFacts(page)
        // Nothing shifts: every row and every label keeps its exact box.
        assert.deepEqual(after.map(({ on: _on, stroke: _stroke, ...box }) => box), before.map(({ on: _on, stroke: _stroke, ...box }) => box),
          `picking ${id} #${index} moved something`)
        return after
      }
      // One choice, an approval's choice and one of several.
      for (const [id, index] of [['r-tone', 1], ['r-publish', 0], ['r-channels', 0], ['r-channels', 2]]) {
        const rows = await at(id, index)
        for (const row of rows.filter(row => row.entry !== 'r-note')) {
          assert.equal(row.stroke, row.on ? '0.38px' : '0px', `${row.entry}: only a chosen answer is inked`)
        }
      }
      // One choice and an approval's choice carry the same ink as one of several.
      const picked = await rowFacts(page)
      for (const [id, n] of [['r-tone', 1], ['r-publish', 0], ['r-channels', 0]]) {
        const row = picked.filter(row => row.entry === id)[n]
        assert.ok(row.on, `${id} #${n} is picked`)
        assert.equal(row.stroke, '0.38px', `${id} #${n}: a picked ${id === 'r-channels' ? 'multi-select' : id === 'r-publish' ? 'approval' : 'single-choice'} answer is inked`)
      }
      // A different choice moves the ink, and nothing else.
      const rows = await at('r-tone', 0)
      assert.deepEqual(rows.filter(row => row.entry === 'r-tone').map(row => row.stroke), ['0.38px', '0px', '0px'])
      // The reply, when its text is the answer: the same ink, and its box
      // is the one it has with the same text unmarked.
      const reply = block(page).locator('[data-request-id="r-note"] textarea')
      await reply.scrollIntoViewIfNeeded()
      await reply.fill('Thank the beta testers')
      await page.waitForFunction(() => document.querySelector('[data-request-id="r-note"] .owner-requests__own--on'))
      const inked = await rowFacts(page)
      const unmark = await page.addStyleTag({ content: '.owner-requests__own--on .qcard__input { -webkit-text-stroke: 0 !important }' })
      const plain = await rowFacts(page)
      await unmark.evaluate(node => node.remove())
      const note = rows => rows.find(row => row.entry === 'r-note')
      assert.equal(note(inked).stroke, '0.38px')
      assert.equal(note(plain).stroke, '0px')
      assert.deepEqual({ ...note(inked), stroke: 0 }, { ...note(plain), stroke: 0 })
    })
  })
}

// Recorded every animation frame while a press is held and released: each
// answer row's paint and box, which DOM nodes draw the block and its entries,
// and where focus is.
function installRecorder() {
  const ids = new WeakMap()
  let next = 0
  const id = node => node ? (ids.get(node) ?? (ids.set(node, ++next), next)) : null
  const opacity = node => {
    let value = 1
    for (let at = node; at && at.nodeType === 1; at = at.parentElement) value *= Number(getComputedStyle(at).opacity)
    return Math.round(value * 1000) / 1000
  }
  window.__frames = []
  const snap = () => {
    const row = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
    const section = row?.querySelector('.owner-requests')
    const box = node => { const rect = node.getBoundingClientRect(); return [rect.x, rect.y, rect.width, rect.height] }
    window.__frames.push({
      row: id(row), section: id(section), sectionBox: box(section), sectionOpacity: opacity(section),
      entries: [...row.querySelectorAll('[data-request-id]')].map(entry => ({ id: id(entry), opacity: opacity(entry), visibility: getComputedStyle(entry).visibility })),
      rows: [...row.querySelectorAll('.qcard__opt, .owner-requests__own')].map(node => {
        const label = node.querySelector('.qcard__opt-label, textarea')
        const mark = node.querySelector('.qcard__mark')
        const style = getComputedStyle(node)
        return {
          id: id(node), on: node.matches('.qcard__opt--on'), opacity: opacity(node), box: box(node),
          background: style.backgroundColor, outline: style.outlineStyle,
          choiceBackground: node.querySelector('.qcard__opt-choice') ? getComputedStyle(node.querySelector('.qcard__opt-choice')).backgroundColor : null,
          label: label && getComputedStyle(label).color, labelOpacity: label && getComputedStyle(label).opacity,
          mark: mark && getComputedStyle(mark).backgroundColor,
        }
      }),
      focus: document.activeElement?.nodeName,
    })
    if (window.__recording) requestAnimationFrame(snap)
  }
  window.__recording = true
  requestAnimationFrame(snap)
}

// A finger's press: down, held as a real tap is (about 100ms), and up.
async function holdAndRelease(page, target, mobile) {
  const box = await target.boundingBox()
  const x = box.x + Math.min(40, box.width / 2)
  const y = box.y + box.height / 2
  if (mobile) {
    const cdp = await page.context().newCDPSession(page)
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] })
    await page.waitForTimeout(100)
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  } else {
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.waitForTimeout(100)
    await page.mouse.up()
  }
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a tap changes only the pick, in one frame: no flash, no remount, no size change (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile, scale: mobile ? 3 : 1 }, async page => {
      for (const [id, index] of [['r-tone', 1], ['r-tone', 0], ['r-publish', 0], ['r-channels', 1]]) {
        const target = option(page, id, index)
        await target.scrollIntoViewIfNeeded()
        await page.waitForTimeout(150)
        await page.evaluate(installRecorder)
        await page.waitForTimeout(80)
        await holdAndRelease(page, target, mobile)
        // The release, and what Chromium holds :active for after a tap.
        await page.waitForTimeout(500)
        const frames = await page.evaluate(() => { window.__recording = false; return window.__frames })
        const first = frames[0]
        const last = frames.at(-1)
        const tapped = (await rowFacts(page)).findIndex((row, n, rows) => row.entry === id
          && rows.slice(0, n).filter(other => other.entry === id).length === index)
        assert.ok(last.rows[tapped].on, `${id} #${index} was picked`)
        for (const [n, frame] of frames.entries()) {
          const where = `${device}, ${id} #${index}, frame ${n}/${frames.length}`
          // The same nodes draw the block and every entry, fully shown.
          assert.equal(frame.row, first.row, `${where}: the block remounted`)
          assert.equal(frame.section, first.section, `${where}: the block remounted`)
          assert.deepEqual(frame.entries, first.entries, `${where}: an entry remounted or faded`)
          assert.deepEqual(frame.sectionBox, first.sectionBox, `${where}: the block moved or resized`)
          assert.equal(frame.sectionOpacity, 1, `${where}: the block faded`)
          for (const [r, row] of frame.rows.entries()) {
            const was = first.rows[r]
            const now = last.rows[r]
            assert.equal(row.id, was.id, `${where}: row ${r} remounted`)
            assert.deepEqual(row.box, was.box, `${where}: row ${r} moved or resized`)
            // No press dip, wash or focus ring on any row, the tapped one included.
            assert.equal(row.opacity, was.opacity, `${where}: row ${r} opacity ${row.opacity}`)
            assert.equal(row.background, 'rgba(0, 0, 0, 0)', `${where}: row ${r} background ${row.background}`)
            assert.equal(row.choiceBackground ?? 'rgba(0, 0, 0, 0)', 'rgba(0, 0, 0, 0)', `${where}: row ${r} choice background`)
            assert.equal(row.outline, 'none', `${where}: row ${r} focus ring on tap`)
            assert.equal(row.labelOpacity ?? '1', '1')
            // Each row is drawn either as it was or as it ends: no in-between.
            const state = ({ label, mark }) => JSON.stringify({ label, mark })
            assert.ok([state(was), state(now)].includes(state(row)), `${where}: row ${r} drew an intermediate ${state(row)}`)
          }
          // The tap never raises the keyboard.
          assert.notEqual(frame.focus, 'TEXTAREA', `${where}: a reply took focus`)
        }
      }
    })
  })
}

// Pointing at an answer with a mouse inks it as a pick does, and moves nothing.
test('a hovered answer reads bolder without moving (desktop)', { skip }, async () => {
  await withPage({ viewport: SIZES[1][1], mobile: false }, async page => {
    assert.equal(await page.evaluate(() => matchMedia('(hover: hover) and (pointer: fine)').matches), true)
    await page.mouse.move(0, 0)
    const rest = await rowFacts(page)
    assert.ok(rest.every(row => row.stroke === '0px'), 'nothing is inked at rest')
    const strip = rows => rows.map(({ stroke: _stroke, ...box }) => box)
    for (const [id, index] of [['r-tone', 0], ['r-tone', 1], ['r-publish', 1], ['r-channels', 1]]) {
      const target = option(page, id, index)
      await target.scrollIntoViewIfNeeded()
      await page.mouse.move(0, 0)
      const before = await rowFacts(page)
      await target.locator('.qcard__opt-label').hover()
      const hovered = await rowFacts(page)
      assert.deepEqual(strip(hovered), strip(before), `hovering ${id} #${index} moved something`)
      const at = hovered.findIndex((row, n, rows) => row.entry === id && rows.slice(0, n).filter(other => other.entry === id).length === index)
      hovered.forEach((row, n) => assert.equal(row.stroke, n === at ? '0.38px' : '0px', `${id} #${index}: only the hovered answer is inked (row ${n})`))
    }
  })
})

// The line a block leaves for questions asked at a reply but not shown there:
// its prompts read in the UI font, grey and on one line, inside the tool row
// (whose "Asked a question" header this does not restyle).
for (const [device, viewport, mobile] of SIZES) {
  test(`a question trace reads in the UI font (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile, scale: mobile ? 3 : 1, query: 'chat=asks&oldMark=1' }, async page => {
      const trace = page.locator('.owner-requests-row--aside').first()
      await trace.waitFor()
      // Captured first, so a build without the change still leaves its picture.
      if (process.env.QA_SHOTS_DIR) {
        await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
        await trace.evaluate(node => {
          const scroller = node.closest('.chat__scroll')
          scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -600, bubbles: true }))
          scroller.scrollTop += node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 160
        })
        await page.mouse.move(0, 0)
        await page.waitForTimeout(300)
        await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${process.env.QA_SHOTS_PREFIX || 'trace'}-${device}.png`) })
      }
      const facts = await trace.evaluate(row => {
        const item = row.querySelector('.owner-requests__trace-list li')
        const style = getComputedStyle(item)
        const root = getComputedStyle(document.documentElement)
        return {
          text: item.textContent, family: style.fontFamily, size: style.fontSize, color: style.color,
          whiteSpace: style.whiteSpace, overflow: style.textOverflow,
          font: root.getPropertyValue('--font').trim(), mono: root.getPropertyValue('--mono').trim(),
          muted: getComputedStyle(row).getPropertyValue('--muted').trim(),
        }
      })
      assert.match(facts.text, /Who is the audience\?/)
      const family = value => value.replaceAll("'", '"').replace(/\s*,\s*/g, ',')
      assert.equal(family(facts.family), family(facts.font), 'the prompts use the UI font, not the tool font')
      assert.notEqual(family(facts.family), family(facts.mono))
      // The context's reading size: 14px, 13px at desktop density.
      assert.equal(facts.size, mobile ? '14px' : '13px')
      assert.equal(facts.whiteSpace, 'nowrap')
      assert.equal(facts.overflow, 'ellipsis')
      const muted = await page.evaluate(value => { const probe = document.createElement('i'); probe.style.color = value; document.body.append(probe); const rgb = getComputedStyle(probe).color; probe.remove(); return rgb }, facts.muted)
      assert.equal(facts.color, muted, 'the prompts are grey')
    })
  })
}

// Before/after captures of picked answers, open and answered (only written
// when QA_SHOTS_DIR is set; QA_SHOTS_PREFIX names them).
for (const [device, viewport, mobile] of SIZES) {
  test(`picked answers capture (${device})`, { skip: skip || (!process.env.QA_SHOTS_DIR && 'QA_SHOTS_DIR not set') }, async () => {
    await withPage({ viewport, mobile, scale: mobile ? 3 : 1 }, async page => {
      for (const [id, index] of [['r-tone', 1], ['r-publish', 0], ['r-channels', 0], ['r-channels', 2]]) {
        const target = option(page, id, index).locator('.qcard__opt-label')
        await target.scrollIntoViewIfNeeded()
        await (mobile ? target.tap() : target.click())
      }
      await block(page).locator('[data-request-id="r-note"] textarea').fill('Thank the beta testers')
      await page.evaluate(() => document.activeElement?.blur())
      await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
      const prefix = process.env.QA_SHOTS_PREFIX || 'select'
      await block(page).evaluate(node => {
        const scroller = node.closest('.chat__scroll')
        scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -600, bubbles: true }))
        scroller.scrollTop += node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 12
      })
      await page.mouse.move(0, 0)
      await page.waitForTimeout(300)
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${prefix}-open-${device}.png`) })
      await block(page).locator('.qcard__submit').click()
      await page.waitForSelector('[data-request-id="r-tone"][data-state="sent"]')
      await page.waitForTimeout(400)
      const sent = page.locator('[data-request-id="r-tone"][data-state="sent"]').first()
      await sent.evaluate(node => {
        const scroller = node.closest('.chat__scroll')
        scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -600, bubbles: true }))
        scroller.scrollTop += node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 24
      })
      await page.waitForTimeout(300)
      await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, `${prefix}-sent-${device}.png`) })
    })
  })
}
