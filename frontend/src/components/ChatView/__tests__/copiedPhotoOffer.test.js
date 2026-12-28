/* The "Paste photo" button: what it adds, what it says when refused. */
import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { createServer } from 'vite'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const root = resolve(import.meta.dirname, '../../../..')
const fixture = '/src/components/ChatView/__tests__/copiedPhotoOffer.fixture.jsx'
const { skip, launch } = await findChromium('the copied-photo offer test')
let vite, browser, cacheDir, origin

before(async () => {
  if (skip) return
  cacheDir = await mkdtemp(join(tmpdir(), 'copied-photo-vite-'))
  vite = await createServer({
    root, cacheDir, configLoader: 'runner', appType: 'custom', logLevel: 'error',
    server: { host: '127.0.0.1', port: 0, hmr: false, ws: false, watch: { ignored: () => true } },
    plugins: [{
      name: 'copied-photo-fixture',
      configureServer(server) {
        server.middlewares.use(async (req, res, next) => {
          if (req.url !== '/offer-test') return next()
          res.setHeader('content-type', 'text/html')
          res.end(await server.transformIndexHtml(req.url,
            `<!doctype html><html><body><div id="root"></div><script type="module" src="${fixture}"></script></body></html>`))
        })
      },
    }],
  })
  await vite.listen()
  origin = `http://127.0.0.1:${vite.httpServer.address().port}`
  browser = await launch()
})

after(async () => {
  await browser?.close()
  await vite?.close()
  if (cacheDir) await rm(cacheDir, { recursive: true, force: true })
})

async function offerPage() {
  const page = await browser.newPage()
  await page.goto(`${origin}/offer-test`)
  await page.waitForFunction(() => window.offerFixture?.openChat)
  const paste = page.locator('.chat__photo-offer-paste')
  const copy = async (...types) => page.evaluate(kinds => { window.offerFixture.copy(...kinds) }, types)
  const added = () => page.evaluate(() => window.offerFixture.added)
  return { page, paste, copy, added }
}

test('a copied photo is offered, pasted on request, and then no longer offered', { skip }, async () => {
  const { page, paste, copy, added } = await offerPage()
  await copy('text/plain')
  assert.equal(await paste.count(), 0)
  await copy('image/png')
  await paste.waitFor()
  assert.deepEqual(await added(), [], 'nothing is read before the tap')
  await page.evaluate(() => { window.offerFixture.read = async () => window.offerFixture.photo() })
  await paste.click()
  await paste.waitFor({ state: 'detached' })
  assert.deepEqual(await added(), [['a', 'image.png']])
  await page.close()
})

test('a refused clipboard says where to allow it, and × ends the offer', { skip }, async () => {
  const { page, paste, copy, added } = await offerPage()
  await page.evaluate(() => {
    window.offerFixture.read = async () => { throw new DOMException('denied', 'NotAllowedError') }
    navigator.permissions.query = async () => ({ state: window.permission })
    window.permission = 'prompt'
  })
  await copy('image/png')
  await paste.click()
  await page.locator('.chat__photo-offer-paste:not([aria-disabled])').waitFor()
  assert.equal(await paste.innerText(), 'Paste photo', 'a question closed without an answer can be asked again')
  await page.evaluate(() => { window.permission = 'denied' })
  await paste.click()
  await page.getByRole('alert').filter({ hasText: 'site settings' }).waitFor()
  await page.getByRole('button', { name: 'Paste photo', exact: true, description: /site settings/ }).waitFor()
  await page.getByRole('button', { name: 'Dismiss copied photo' }).click()
  await paste.waitFor({ state: 'detached' })
  assert.deepEqual(await added(), [])
  await page.close()
})

test('a photo still being read when another chat opens is added to neither', { skip }, async () => {
  const { page, paste, copy, added } = await offerPage()
  await page.evaluate(() => {
    window.offerFixture.read = () => new Promise(resolve => { window.finishRead = () => resolve(window.offerFixture.photo()) })
  })
  await copy('image/png')
  await paste.click()
  await page.waitForFunction(() => window.finishRead)
  await page.evaluate(async () => {
    window.offerFixture.openChat('b')
    await new Promise(resolve => setTimeout(resolve, 50))
    window.finishRead()
    await new Promise(resolve => setTimeout(resolve, 50))
  })
  assert.deepEqual(await added(), [])
  assert.equal(await paste.count(), 1, 'the photo is still there to paste')
  await page.close()
})
