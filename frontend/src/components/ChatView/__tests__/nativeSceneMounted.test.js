// Native chat scenes in Chromium, through the app's own Vite config
// (nativeScene.fixture.jsx): a scene that cannot load or loses its graphics
// context stays a local, readable notice inside an otherwise intact reply, a
// scene far outside the transcript's view holds no WebGL context, and keyboard
// focus, the notice and held pointers follow each fresh canvas correctly.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const root = resolve(import.meta.dirname, '../../../..')
const FIXTURE = '/src/components/ChatView/__tests__/nativeScene.fixture.jsx'
const { skip, launch } = await findChromium('the mounted native scene test')
let vite, http, browser, viteCache, origin

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'native-scene-vite-'))
  http = createHttpServer(async (req, res) => {
    if (req.url.startsWith('/fixture')) {
      res.writeHead(200, { 'Content-Type': 'text/html' })
      res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head></head><body><div id="root"></div><script type="module" src="${FIXTURE}"></script></body></html>`))
    } else vite.middlewares(req, res)
  })
  // Vite's browser client connects even with HMR off. Keep it on this
  // fixture's random port instead of competing with other tests on 24678.
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
    server: { middlewareMode: true, hmr: false, ws: { server: http } }, appType: 'custom', logLevel: 'error' })
  await new Promise(resolve => http.listen(0, '127.0.0.1', resolve))
  origin = `http://127.0.0.1:${http.address().port}`
  browser = await launch()
})

after(async () => {
  await browser?.close()
  http?.closeAllConnections?.()
  if (http) await new Promise(resolve => http.close(resolve))
  if (vite) await vite.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

async function open(query, { block, init, hasTouch = false } = {}) {
  const page = await browser.newPage({ viewport: { width: 800, height: 700 }, hasTouch })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  if (block) await page.route(block, route => route.abort())
  if (init) await page.addInitScript(init)
  await page.goto(`${origin}/fixture?${query}`)
  await page.getByText('After the scene.').waitFor({ timeout: 60000 })
  return { page, errors }
}

test('a scene whose code fails to download leaves the reply and controls in place', { skip, timeout: 120000 }, async () => {
  const { page, errors } = await open('scene=ball', { block: '**/BallBlock.jsx*' })
  try {
    const notice = page.getByRole('status').filter({ hasText: 'Couldn’t load the ball. Reload the page to try again.' })
    await notice.waitFor({ timeout: 30000 })
    assert.equal(await page.getByText('Before the scene.').isVisible(), true)
    assert.equal(await page.getByText('After the scene.').isVisible(), true)
    assert.equal(await page.getByRole('button', { name: 'Send' }).isVisible(), true)
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('a scene notice stays readable over the tree’s dark backdrop in the light theme', { skip, timeout: 120000 }, async () => {
  const { page } = await open('scene=christmas-tree', { block: '**/ChristmasTreeBlock.jsx*' })
  try {
    // The stock light palette, which the backdrop's fixed dark gradient ignores.
    await page.addStyleTag({ content: ':root { --surface: #f6f5f3; --text: #1c1b1a; --muted: #6b6864; }' })
    const notice = page.getByRole('status').filter({ hasText: 'Couldn’t load the Christmas tree.' })
    await notice.waitFor({ timeout: 30000 })
    const { color, background } = await notice.evaluate(node => {
      const style = getComputedStyle(node)
      return { color: style.color, background: style.backgroundColor }
    })
    const channels = value => value.match(/[\d.]+/g).map(Number)
    const luminance = value => {
      const [r, g, b] = channels(value).slice(0, 3).map(channel => {
        const c = channel / 255
        return c <= .03928 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4
      })
      return .2126 * r + .7152 * g + .0722 * b
    }
    const [, , , alpha = 1] = channels(background)
    assert.equal(alpha, 1, `the notice paints its own surface, not the backdrop (${background})`)
    const [light, dark] = [luminance(color), luminance(background)].sort((a, b) => b - a)
    assert.ok((light + .05) / (dark + .05) >= 4.5, `${color} on ${background} is readable`)
  } finally {
    await page.close()
  }
})

// Counts the WebGL contexts scenes open and the draw calls they make.
function probeWebGl() {
  const probe = window.sceneProbe = { contexts: [], draws: 0 }
  const getContext = HTMLCanvasElement.prototype.getContext
  HTMLCanvasElement.prototype.getContext = function (type, ...rest) {
    const context = getContext.call(this, type, ...rest)
    if (/webgl/.test(type) && context && !probe.contexts.includes(context)) probe.contexts.push(context)
    return context
  }
  for (const name of ['drawArrays', 'drawElements', 'drawArraysInstanced', 'drawElementsInstanced']) {
    const draw = WebGL2RenderingContext.prototype[name]
    WebGL2RenderingContext.prototype[name] = function (...args) {
      probe.draws += 1
      return draw.apply(this, args)
    }
  }
}

// Whether the ball was drawn, or false when this Chromium has no WebGL.
async function ballDrawn(page) {
  const drawn = page.waitForFunction(() => window.sceneProbe.draws > 0, null, { timeout: 30000 }).then(() => true)
  const noWebGl = page.getByText('This browser couldn’t draw').waitFor({ timeout: 30000 }).then(() => false)
  drawn.catch(() => {})
  noWebGl.catch(() => {})
  return Promise.race([drawn, noWebGl])
}

test('a lost graphics context shows a notice and the restored scene is drawn again', { skip, timeout: 120000 }, async t => {
  const { page } = await open('scene=ball', { init: probeWebGl })
  try {
    if (!await ballDrawn(page)) return t.skip('this Chromium has no WebGL')
    await page.evaluate(() => {
      window.loseContext = window.sceneProbe.contexts[0].getExtension('WEBGL_lose_context')
      window.loseContext.loseContext()
    })
    const notice = page.getByRole('status').filter({ hasText: 'The browser paused the 3D beach ball.' })
    await notice.waitFor()
    const before = await page.evaluate(() => window.sceneProbe.draws)
    await page.evaluate(() => window.loseContext.restoreContext())
    await notice.waitFor({ state: 'detached' })
    await page.waitForFunction(count => window.sceneProbe.draws > count, before, { timeout: 10000 })
  } finally {
    await page.close()
  }
})

test('a scene holds a WebGL context only while it is near the transcript view', { skip, timeout: 120000 }, async t => {
  const { page } = await open('scene=ball&far', { init: probeWebGl })
  try {
    await page.waitForTimeout(500)
    assert.equal(await page.evaluate(() => window.sceneProbe.contexts.length), 0)
    await page.locator('.chat__scroll').evaluate(node => { node.scrollTop = 4000 })
    if (!await ballDrawn(page)) return t.skip('this Chromium has no WebGL')
    await page.locator('.chat__scroll').evaluate(node => { node.scrollTop = 0 })
    await page.waitForFunction(() => window.sceneProbe.contexts[0].isContextLost(), null, { timeout: 10000 })
    assert.equal(await page.getByText('The browser paused').count(), 0)
  } finally {
    await page.close()
  }
})

// Resolves once the scenes on the page have made more than `count` draw calls.
const drawnSince = (page, count) => page.waitForFunction(seen => window.sceneProbe.draws > seen, count, { timeout: 10000 })
const sceneHasFocus = page => page.locator('.md-orbit').evaluate(node => node.contains(document.activeElement))

test('a far scene focused from the keyboard keeps focus and turns on arrow keys', { skip, timeout: 120000 }, async t => {
  const { page } = await open('scene=ball&far', { init: probeWebGl })
  try {
    await page.locator('.md-orbit canvas').waitFor({ state: 'attached' })
    // Focusing scrolls the scene into view, which gives it a fresh canvas.
    await page.keyboard.press('Tab')
    if (!await ballDrawn(page)) return t.skip('this Chromium has no WebGL')
    assert.equal(await sceneHasFocus(page), true)
    const before = await page.evaluate(() => window.sceneProbe.draws)
    await page.keyboard.press('ArrowRight')
    await drawnSince(page, before)
  } finally {
    await page.close()
  }
})

test('drawing again from the keyboard returns focus to the scene', { skip, timeout: 120000 }, async t => {
  const { page } = await open('scene=ball', { init: probeWebGl })
  try {
    if (!await ballDrawn(page)) return t.skip('this Chromium has no WebGL')
    await page.evaluate(() => window.sceneProbe.contexts[0].getExtension('WEBGL_lose_context').loseContext())
    const retry = page.getByRole('button', { name: 'Draw again' })
    await retry.focus()
    const before = await page.evaluate(() => window.sceneProbe.draws)
    await page.keyboard.press('Enter')
    await retry.waitFor({ state: 'detached' })
    await drawnSince(page, before)
    assert.equal(await sceneHasFocus(page), true)
  } finally {
    await page.close()
  }
})

test('a scene that lost its context and scrolled away comes back drawn, without the notice', { skip, timeout: 120000 }, async t => {
  const { page } = await open('scene=ball&far', { init: probeWebGl })
  const scroller = page.locator('.chat__scroll')
  try {
    await scroller.evaluate(node => { node.scrollTop = 4000 })
    if (!await ballDrawn(page)) return t.skip('this Chromium has no WebGL')
    await page.evaluate(() => window.sceneProbe.contexts[0].getExtension('WEBGL_lose_context').loseContext())
    const notice = page.getByText('The browser paused')
    await notice.waitFor()
    await scroller.evaluate(node => { node.scrollTop = 0 })
    await notice.waitFor({ state: 'detached' })
    const before = await page.evaluate(() => window.sceneProbe.draws)
    await scroller.evaluate(node => { node.scrollTop = 4000 })
    await drawnSince(page, before)
    assert.equal(await notice.count(), 0)
  } finally {
    await page.close()
  }
})

test('a drag released while its scene was away does not block the next drag', { skip, timeout: 120000 }, async t => {
  const { page } = await open('scene=ball&far', { init: probeWebGl, hasTouch: true })
  const scroller = page.locator('.chat__scroll')
  const showScene = () => page.locator('.md-orbit').evaluate(node => node.scrollIntoView({ block: 'center' }))
  try {
    await page.locator('.md-orbit canvas').waitFor({ state: 'attached' })
    await showScene()
    if (!await ballDrawn(page)) return t.skip('this Chromium has no WebGL')
    const box = await page.locator('.md-orbit canvas').boundingBox()
    const [x, y] = [box.x + box.width / 2, box.y + box.height / 2]
    await page.mouse.move(x, y)
    await page.mouse.down()
    await scroller.evaluate(node => { node.scrollTop = 0 })
    await page.waitForFunction(() => window.sceneProbe.contexts[0].isContextLost(), null, { timeout: 10000 })
    await page.mouse.up()
    let before = await page.evaluate(() => window.sceneProbe.draws)
    await showScene()
    await drawnSince(page, before)
    await page.waitForTimeout(300)
    before = await page.evaluate(() => window.sceneProbe.draws)
    // One finger, sideways: a different pointer from the released mouse.
    const cdp = await page.context().newCDPSession(page)
    const touch = (type, dx) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints: type === 'touchEnd' ? [] : [{ x: x + dx, y }] })
    await touch('touchStart', 0)
    for (const dx of [10, 20, 30, 40]) await touch('touchMove', dx)
    await touch('touchEnd', 40)
    await drawnSince(page, before)
  } finally {
    await page.close()
  }
})
