/* Pending chat images must explain their reserved space without shifting it. */
import { readFileSync } from 'node:fs'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const location = { origin: 'http://localhost', href: 'http://localhost/shell/' }
globalThis.window = { location, innerWidth: 900, innerHeight: 800 }
globalThis.location = location
const vite = await createSsrRenderServer({
  noExternal: ['dompurify'],
  plugins: [{
    name: 'dompurify-ssr-stub', enforce: 'pre',
    resolveId: id => id === 'dompurify' ? '\0dompurify-stub' : null,
    load: id => id === '\0dompurify-stub'
      ? 'export default { sanitize: value => String(value) }' : null,
  }],
})
after(() => vite.close())
const { ExpandableImage } = await vite.ssrLoadModule('/src/components/ChatView/markdown/InlineContent.jsx')
const href = '/api/chats/image-fixture/media/preview.png'

function render(extra = {}) {
  return renderToStaticMarkup(createElement(ExpandableImage, {
    href, alt: 'A chart', imageIndex: 0, ...extra,
  }))
}

test('a valid unresolved image shows loading inside its reserved frame on first paint', () => {
  const html = render()
  assert.match(html, /class="md-image-frame"/)
  assert.match(html, /aria-busy="true"/)
  assert.match(html, /Loading image/)
  assert.doesNotMatch(html, /<img/, 'token resolution has not mounted the image yet')
})

test('the pending treatment preserves server-provided frame dimensions', () => {
  const html = render({ mediaDimensions: { [href]: { width: 800, height: 400 } } })
  assert.match(html, /--md-image-ratio:800 \/ 400/)
  assert.match(html, /class="md-image-frame"/)
  assert.match(html, /Loading image/)
})

test('invalid and explicitly unreadable paths retain their existing semantics', () => {
  assert.equal(render({ href: 'javascript:alert(1)' }), '')
  const html = render({ mediaDimensions: { [href]: null } })
  assert.match(html, /Image unavailable/)
  assert.doesNotMatch(html, /Loading image/)
})

const { skip, launch } = await findChromium('chat preview keyboard sizing')

test('a keyboard resize and repaint leave portrait and square previews at their reading size', { skip }, async t => {
  const browser = await launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 426, height: 860 }, hasTouch: true })
  const frame = (width, height) => render({ mediaDimensions: { [href]: { width, height } } })
  const frames = frame(959, 1935) + frame(1254, 1254) + frame(10, 1000)
  await page.setContent(`<main>${frames}</main><input>`)
  await page.addStyleTag({ path: new URL('../markdown.css', import.meta.url).pathname })
  await page.addScriptTag({
    type: 'module',
    content: readFileSync(new URL('../../../lib/softKeyboard.js', import.meta.url), 'utf8'),
  })
  const sizes = () => page.locator('.md-image-frame').evaluateAll(nodes =>
    nodes.map(node => [node.offsetWidth, node.offsetHeight]))
  const before = await sizes()
  assert.deepEqual(before[0], [238, 480], 'portrait width hugs the capped image')
  assert.deepEqual(before[1], [410, 410], 'square stays in the available column')
  assert.deepEqual(before[2], [120, 480], 'very tall images retain the minimum width')
  await page.focus('input')
  await page.setViewportSize({ width: 426, height: 510 })
  assert.deepEqual(await sizes(), before, 'on opening, before any render')
  await page.keyboard.type('x')
  await page.locator('main').evaluate((main, html) => { main.innerHTML = html }, frames)
  assert.deepEqual(await sizes(), before, 'even a new frame while typing')
  await page.setViewportSize({ width: 426, height: 860 })
  assert.deepEqual(await sizes(), before, 'on dismissal')
  await page.setViewportSize({ width: 860, height: 426 })
  await page.waitForFunction(() => document.querySelector('.md-image-frame').offsetHeight === 256)
  assert.deepEqual((await sizes())[0], [127, 256], 'rotation uses its own height cap')
})
