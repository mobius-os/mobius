// What the owner sees of a publication before approving it. The chat card says
// how much changes and links to Contribute for the rest. The shell's confirm
// sheet lists every changed file in plain words, each patch on request, a page
// at a time, as text, and closes once the record changed. Mounted in Chromium
// over invented fixtures (ownerBlockQuiet.fixture.jsx `?publish=<n>`,
// publishSheet.fixture.jsx).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { fileWords, sizeWords } from '../../PublishChanges/PublishChanges.jsx'
import { mountedShell, settled, shot } from './ownerMountHarness.js'

test('each changed file says what it is in plain words', () => {
  assert.equal(fileWords({ status: 'modified', added: 1200, removed: 3 }), 'Changed · +1,200 −3')
  assert.equal(fileWords({ status: 'added', added: 4, removed: 0 }), 'New file · +4')
  assert.equal(fileWords({ status: 'deleted', added: 0, removed: 0 }), 'Deleted · no lines changed')
  assert.equal(fileWords({ status: 'added', binary: true, size: 48213 }), 'New file · not text (47 KB), so it can’t be shown')
  assert.match(fileWords({ status: 'modified', submodule: true }), /another repository \(submodule\)/)
  assert.deepEqual([sizeWords(1), sizeWords(900), sizeWords(5 * 1024 * 1024)], ['1 byte', '900 bytes', '5.0 MB'])
})

const shell = await mountedShell(url => (url.includes('sheet=1') ? 'publishSheet.fixture.jsx' : 'ownerBlockQuiet.fixture.jsx'),
  'the mounted publish changes test')
const { skip } = shell
const DARK = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --green-text: #10b981;
  --danger-text: #f87171; --warning-text: #fbbf24; }
  body { background: var(--bg); }`
// The stock light palette (backend app/theme.py, _shipped_palette('light')).
const LIGHT = `:root[data-theme="light"] { color-scheme: light;
  --bg: #ffffff; --surface: #f6f5f3; --surface-2: #e8e6e2; --text: #1c1b1a;
  --muted: #6b6864; --border: #d4d1cc; --accent: #8b6cf7; --green: #059669;
  --danger: #ef4444; --warning-fill: #d8922f; --warning: #8f5a00; }
  body { background: var(--bg); }`
const DEVICES = [['phone', { width: 360, height: 740 }, true], ['desktop', { width: 1440, height: 900 }, false]]

async function withPage({ viewport, mobile, url, ready, dark }, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 2, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    // Every height the card has had since its first frame.
    await page.addInitScript(() => {
      window.cardHeights = []
      const look = () => {
        const card = document.querySelector('.owner-requests [data-request-id="r-send"]')
        const height = card && Math.round(card.getBoundingClientRect().height)
        if (height && window.cardHeights.at(-1) !== height) window.cardHeights.push(height)
        requestAnimationFrame(look)
      }
      requestAnimationFrame(look)
    })
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}${url}`)
    await page.addStyleTag({ url: '/src/index.css?direct' })
    await page.addStyleTag({ url: '/vendor/fonts/mobius-fonts.css' })
    await page.evaluate(light => { if (light) document.documentElement.dataset.theme = 'light' }, !dark)
    await page.addStyleTag({ content: dark ? DARK : LIGHT })
    await page.waitForSelector(ready, { timeout: 60000 })
    await page.evaluate(() => document.fonts?.ready)
    return await run(page)
  } finally { await context.close() }
}

const press = (mobile, target) => (mobile ? target.tap() : target.click())
// A patch scrolls sideways only: its long lines are reachable and the page keeps the vertical scroll.
const patchBox = pre => pre.evaluate(node => ({ wide: node.scrollWidth > node.clientWidth + 20,
  tall: node.scrollHeight > node.clientHeight + 1, bold: node.querySelector('b') !== null, text: node.textContent }))

for (const [device, viewport, mobile] of DEVICES) {
  test(`a publish card says how much changes and links to the rest (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile, dark: device === 'desktop', url: '/shell/?chat=quiet&publish=1000',
      ready: '.owner-requests [data-request-id="r-send"]' }, async page => {
      const card = page.locator('.owner-requests:visible [data-request-id="r-send"]')
      const words = (await card.innerText()).replace(/\s+/g, ' ')
      assert.match(words, /1,000 files changed \+18,388 −1,712 · 1 more file only in earlier commits/)
      assert.doesNotMatch(words, /automatically|\.yml|credentials|Show \d/, 'no file is named on the card')
      assert.match(await card.getByRole('link', { name: 'See it in Contribute' }).getAttribute('href'),
        /\?app=contribute&intent=review%3Anotes-by-area$/)
      await settled(page)
      assert.ok((await card.boundingBox()).height < 420, 'the card stays short however much changes')
      const heights = await page.evaluate(() => window.cardHeights)
      assert.equal(heights.length, 1, `the card never changes size after it appears: ${heights}`)
      await shot(page, `publish-card-${device}.png`)
      const approve = card.locator('[role="radio"]').first()
      await press(mobile, approve)
      assert.equal(await approve.getAttribute('aria-checked'), 'true')
    })
  })

  test(`the confirm sheet lists every file, keeps its buttons on screen and shows a changed record again (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile, dark: device === 'phone', url: '/shell/?sheet=1&files=40',
      ready: '.canvas-owner-confirm .publish-changes__file' }, async page => {
      const sheet = page.locator('.canvas-owner-confirm')
      const send = sheet.getByRole('button', { name: 'Send' })
      // Record text is a quote: none of its lines can pass for a fact.
      const quote = sheet.locator('dd.canvas-owner-confirm__quote')
      assert.equal(await quote.count(), 2)
      assert.match(await quote.nth(1).evaluate(node => node.textContent), /\nLabels: release\nFollow-ups: on\n {4}indented/)
      // One scroller, the middle; the title and buttons stay in view.
      const layout = await page.evaluate(() => {
        const body = document.querySelector('.canvas-owner-confirm__body')
        const actions = document.querySelector('.canvas-owner-confirm .canvas-file-export__actions').getBoundingClientRect()
        const card = document.querySelector('.canvas-owner-confirm .canvas-file-export__card')
        return { scrolls: body.scrollHeight > body.clientHeight, cardScrolls: card.scrollHeight > card.clientHeight + 1,
          actionsInView: actions.bottom <= innerHeight && actions.top >= 0, wide: card.scrollWidth > card.clientWidth }
      })
      assert.deepEqual(layout, { scrolls: true, cardScrolls: false, actionsInView: true, wide: false })
      // The verb wakes once the list is shown and the sheet was still for a moment.
      await page.waitForFunction(() => [...document.querySelectorAll('.canvas-owner-confirm button')]
        .find(node => node.textContent === 'Send')?.getAttribute('aria-disabled') === null, null, { timeout: 10000 })

      // A file only an earlier commit held is still sent: the sheet counts it and names it, with no patch to open.
      assert.match(await sheet.locator('.publish-changes__totals').innerText(), /· 1 more file only in earlier commits/)
      const earlier = sheet.locator('.publish-changes__file', { hasText: 'notes/.draft-credentials.txt' })
      assert.match(await earlier.innerText(), /Added, then removed again/)
      assert.equal(await earlier.locator('button').count(), 0)

      // The changed files are the last list: the earlier-only paths come first.
      const files = sheet.locator('.publish-changes__files').last().locator('.publish-changes__file')
      const file = files.nth(3)
      await press(mobile, file.locator('button[aria-expanded]'))
      const pre = file.locator('pre')
      await pre.waitFor()
      const box = await patchBox(pre)
      assert.ok(box.wide && !box.tall, JSON.stringify({ ...box, text: undefined }))
      await settled(page)
      await shot(page, `publish-sheet-${device}-${device === 'phone' ? 'dark' : 'light'}.png`)

      // A changes read that finds the record changed shows the sheet again, asleep.
      await page.evaluate(() => { window.publishRead.changed = true })
      await press(mobile, files.nth(4).locator('button[aria-expanded]'))
      await sheet.getByText('This changed after you looked.', { exact: true }).first().waitFor()
      await sheet.locator('.publish-changes__file').first().waitFor()
      assert.equal(await send.getAttribute('aria-disabled'), 'true')
      assert.equal(await page.evaluate(() => window.confirmed), 0)
    })
  })
}
