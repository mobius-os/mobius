// The Auto sidebar peek over an app frame, in Chromium (Review Bot, PR #2683):
// the frame swallows moves, presses and keys, so leaving the sidebar into the
// app must close the peek at the sidebar's own boundary, and the app's next
// click must still reach the app.
//
// The frame here is same-origin (srcdoc, no sandbox): it swallows the shell's
// pointer, key and focus events just like an app frame, while staying in the
// page's process. A sandboxed, cross-origin frame needs a separate renderer,
// which the CI browser (--no-sandbox) closed during setup.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const { skip, launch } = await findChromium('the sidebar peek frame test')
const source = await readFile(resolve(import.meta.dirname, '../sidebarPeek.js'), 'utf8')
let browser

before(async () => { if (!skip) browser = await launch() })
after(async () => { await browser?.close() })

const PAGE = `<!doctype html><html><body style="margin:0">
  <div class="drawer" style="position:fixed;left:0;top:0;width:200px;height:400px;background:#333"></div>
  <iframe style="position:fixed;left:200px;top:0;width:400px;height:400px;border:0"
    srcdoc="<body style='margin:0;height:400px'><script>addEventListener('click',()=>parent.postMessage('app-click','*'))</script></body>"></iframe>
</body></html>`

async function open() {
  const page = await browser.newPage({ viewport: { width: 600, height: 400 } })
  await page.setContent(PAGE)
  await page.frames()[1].waitForLoadState()
  await page.evaluate(() => {
    window.peekCloses = 0
    window.appClicks = 0
    addEventListener('message', (event) => { if (event.data === 'app-click') window.appClicks += 1 })
  })
  await page.addScriptTag({ type: 'module', content: `${source}\nwindow.__stop = watchSidebarPeek(() => { window.peekCloses += 1 })` })
  await page.waitForFunction(() => typeof window.__stop === 'function')
  return page
}

test('leaving the peek straight into an app frame closes it, and the app keeps its click', { skip }, async () => {
  const page = await open()
  try {
    await page.mouse.move(100, 200)
    await page.mouse.move(400, 200, { steps: 8 })
    await page.waitForFunction(() => window.peekCloses > 0, null, { timeout: 2000 })
    await page.mouse.click(400, 200)
    await page.waitForFunction(() => window.appClicks === 1, null, { timeout: 2000 })
  } finally { await page.close() }
})

test('moving within the peek keeps it open', { skip }, async () => {
  const page = await open()
  try {
    await page.mouse.move(20, 50)
    await page.mouse.move(180, 350, { steps: 8 })
    await page.waitForTimeout(500)
    assert.equal(await page.evaluate(() => window.peekCloses), 0)
  } finally { await page.close() }
})

test('focus moving into the app frame closes the peek', { skip }, async () => {
  const page = await open()
  try {
    await page.evaluate(() => document.querySelector('iframe').focus())
    await page.waitForFunction(() => window.peekCloses > 0, null, { timeout: 2000 })
  } finally { await page.close() }
})
