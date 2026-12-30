// One Projects component in Chromium, for what only a real page can show: what
// a press reaches, where focus goes, what fits. A test names a fixture module
// that mounts the component over an in-page fake backend, and opens it with
// its own query.
import { before, after, afterEach } from 'node:test'
import { createServer as createHttpServer } from 'node:http'
import { createPageTestServer } from './pageTestServer.mjs'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { findChromium } from './chromium.mjs'

const PDF_WORKER = '/vendor/pdfjs/pdf.worker.mjs'

/** `{ skip, open(query, context) }`, where `open` resolves to a page showing
 *  `/src/lib/__tests__/<fixture>`; `context` is Playwright's browser context
 *  options. Each page closes with the test that opened it: left open, a
 *  file's pages together took about a gigabyte. */
export async function mountedFixture(fixture) {
  const { skip, launch } = await findChromium('the mounted Projects tests')
  let vite, http, browser, viteCache
  const opened = []

  before(async () => {
    if (skip) return
    viteCache = await mkdtemp(join(tmpdir(), 'mounted-fixture-vite-'))
    vite = await createPageTestServer(viteCache)
    http = createHttpServer(async (req, res) => {
      if (req.url.startsWith('/fixture')) {
        res.writeHead(200, { 'Content-Type': 'text/html' })
        res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="/src/lib/__tests__/${fixture}"></script></body></html>`))
      } else if (req.url === PDF_WORKER) {
        // The image build copies PDF.js's worker there (Dockerfile).
        res.writeHead(200, { 'Content-Type': 'text/javascript' })
        res.end(await readFile(createRequire(import.meta.url).resolve('pdfjs-dist/build/pdf.worker.mjs')))
      } else vite.middlewares(req, res)
    })
    await new Promise(done => http.listen(0, '127.0.0.1', done))
    browser = await launch()
  })

  afterEach(() => Promise.all(opened.splice(0).map(context => context.close())))

  after(async () => {
    await browser?.close()
    http?.closeAllConnections?.()
    if (http) await new Promise(done => http.close(done))
    if (vite) await vite.close()
    if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
  })

  async function open(query = {}, options = {}) {
    const context = await browser.newContext(options)
    opened.push(context)
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`http://127.0.0.1:${http.address().port}/fixture?${new URLSearchParams(query)}`)
    // The first page waits for Vite to prepare its modules.
    await page.waitForFunction(() => document.getElementById('root').childElementCount > 0, null, { timeout: 60000 })
    return page
  }
  return { skip, open }
}
