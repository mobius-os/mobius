// One Projects component in Chromium, for what only a real page can show: what
// a press reaches, where focus goes, what fits. A test names a fixture module
// that mounts the component over an in-page fake backend, and opens it with
// its own query.
import { afterEach } from 'node:test'
import { servedPages } from './servedPages.mjs'

/** `{ skip, open(query, context) }`, where `open` resolves to a page showing
 *  `/src/lib/__tests__/<fixture>`; `context` is Playwright's browser context
 *  options. Each page closes with the test that opened it: left open, a
 *  file's pages together took about a gigabyte. */
export async function mountedFixture(fixture) {
  const served = await servedPages(() => `/src/lib/__tests__/${fixture}`, 'the mounted Projects tests', { at: '/fixture' })
  const opened = []
  afterEach(() => Promise.all(opened.splice(0).map(context => context.close())))

  async function open(query = {}, options = {}) {
    const context = await served.browser.newContext(options)
    opened.push(context)
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${served.origin}/fixture?${new URLSearchParams(query)}`)
    await page.waitForFunction(() => document.getElementById('root').childElementCount > 0, null, { timeout: 60000 })
    return page
  }
  return { skip: served.skip, open }
}
