// The mounted owner-block and foot panel suites' shared harness: a fixture
// from this folder (the real App with an in-page fake backend, or the foot
// above the composer on its own), served by Vite, in Chromium. As the mounted
// Shell test: CI installs Playwright's Chromium and must run these; elsewhere
// CHROME_BIN or an installed Playwright Chromium is used, and without one the
// suites are skipped (not failed).
import { before, after } from 'node:test'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, mkdir } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const root = resolve(import.meta.dirname, '../../../..')
export const FIXTURES = '/src/components/ChatView/__tests__'

/** Serve /shell/ with the fixture `fixtureFor(url)` names, for this file's
 * tests. The returned object's `origin` and `browser` are set once `before`
 * has run; `skip` is a test option. */
export async function mountedShell(fixtureFor, purpose) {
  const { skip, launch } = await findChromium(purpose)
  const shell = { skip, origin: null, browser: null }
  let vite, http, viteCache
  before(async () => {
    if (skip) return
    viteCache = await mkdtemp(join(tmpdir(), 'owner-block-vite-'))
    vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'), configLoader: 'runner',
      server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
    http = createHttpServer(async (req, res) => {
      if (req.url.startsWith('/shell/')) {
        res.writeHead(200, { 'Content-Type': 'text/html' })
        res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="${FIXTURES}/${fixtureFor(req.url)}"></script></body></html>`))
      } else vite.middlewares(req, res)
    })
    await new Promise(done => http.listen(0, '127.0.0.1', done))
    shell.origin = `http://127.0.0.1:${http.address().port}`
    shell.browser = await launch()
  })
  after(async () => {
    await shell.browser?.close()
    http?.closeAllConnections?.()
    if (http) await new Promise(done => http.close(done))
    if (vite) await vite.close()
    if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
  })
  return shell
}

/** Resolves once the page is quiet: no fixture request in flight, and the
 * visible chat's scroll position, scroll height and DOM unchanged for
 * `frames` animation frames in a row. Waits for a condition, not a time. */
export function settled(page, frames = 8) {
  return page.evaluate(count => new Promise((done, fail) => {
    let mutated = false
    const observer = new MutationObserver(() => { mutated = true })
    observer.observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true })
    let quiet = 0
    let last = null
    let left = 1200
    const tick = () => {
      if ((left -= 1) < 0) {
        observer.disconnect()
        fail(Error(`the page never settled (fetches in flight: ${window.ownerFetchesInFlight})`))
        return
      }
      const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
      const now = scroller ? `${Math.round(scroller.scrollTop)}/${scroller.scrollHeight}` : ''
      const still = !mutated && now === last && !(window.ownerFetchesInFlight > 0)
      quiet = still ? quiet + 1 : 0
      mutated = false
      last = now
      if (quiet >= count) {
        observer.disconnect()
        done()
      } else requestAnimationFrame(tick)
    }
    requestAnimationFrame(tick)
  }), frames)
}

export async function shot(page, name) {
  if (!process.env.QA_SHOTS_DIR) return
  await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
  await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, name) })
}
