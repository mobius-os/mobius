// The image strip in Chromium: which pictures it asks for, and when its edges
// say there are more. The strip's text and states are in viewedImages.test.js.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'viewedImages.fixture.jsx', 'the mounted image strip test')
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64')

test('only pictures near the reader load, and a fading edge marks the rest', { skip: shell.skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 390, height: 844 } })
  try {
    const page = await context.newPage()
    const asked = new Set()
    await page.route('**/api/chats/pictures/media-token', route => route.fulfill({ json: { token: 'test' } }))
    await page.route('**/api/chats/pictures/media/*', route => {
      asked.add(new URL(route.request().url()).pathname.split('/').pop())
      return route.fulfill({ contentType: 'image/png', body: png })
    })
    await page.goto(`${shell.origin}/shell/`)
    const strips = page.locator('.chat__viewed-strip')
    const fades = () => strips.first().evaluate(row => ['--fade-start', '--fade-end'].map(name => parseFloat(row.style.getPropertyValue(name))))
    await strips.first().locator('img').first().waitFor()

    assert.ok(asked.has('top-0.png'))
    assert.ok(!asked.has('top-13.png'), 'a picture scrolled out of the strip waits')
    assert.ok(![...asked].some(name => name.startsWith('far')), 'a strip far below waits')
    let [start, end] = await fades()
    assert.equal(start, 0)
    assert.ok(end > 0, 'more pictures lie to the right')

    // Reach the end: pictures arriving on the way can widen the row again.
    await page.waitForFunction(() => {
      const row = document.querySelector('.chat__viewed-strip')
      row.scrollLeft = row.scrollWidth
      return row.lastElementChild.querySelector('img') && parseFloat(row.style.getPropertyValue('--fade-end')) < 1
    })
    ;[start] = await fades()
    assert.ok(start > 0, 'earlier pictures lie to the left')

    await page.locator('.chat__scroll').evaluate(node => { node.scrollTop = node.scrollHeight })
    await strips.last().locator('img').nth(1).waitFor()
    assert.ok(asked.has('far-0.png') && asked.has('far-1.png'))
    // Two pictures fit, so neither edge fades.
    assert.deepEqual(await strips.last().evaluate(row => ['--fade-start', '--fade-end'].map(name => parseFloat(row.style.getPropertyValue(name)))), [0, 0])
  } finally { await context.close() }
})
