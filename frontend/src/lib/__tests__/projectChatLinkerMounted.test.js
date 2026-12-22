// "Add an existing chat" in Chromium (projectChatLinker.fixture.jsx): moving a
// chat out of another project asks first, in a question that belongs to the
// picker, and only chats the picker shows can be picked with the keyboard.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createHttpServer } from 'node:http'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm, access, constants } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '../../..')
const FIXTURE = '/src/lib/__tests__/projectChatLinker.fixture.jsx'
let vite, http, browser, viteCache, origin

// As the other mounted tests: CI installs Playwright's Chromium and must run
// this; elsewhere CHROME_BIN or an installed Playwright Chromium is used, and
// without one the test is skipped (not failed).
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
if (!found && process.env.CI) throw Error('Mounted Projects tests require Playwright Chromium in CI.')
const skip = found ? false : 'Chromium not found; set CHROME_BIN to run the mounted chat picker test.'

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'project-chat-linker-vite-'))
  vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  http = createHttpServer(async (req, res) => {
    if (req.url.startsWith('/picker')) {
      res.writeHead(200, { 'Content-Type': 'text/html' })
      res.end(await vite.transformIndexHtml(req.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="root"></div><script type="module" src="${FIXTURE}"></script></body></html>`))
    } else vite.middlewares(req, res)
  })
  await new Promise(resolve => http.listen(0, '127.0.0.1', resolve))
  origin = `http://127.0.0.1:${http.address().port}`
  browser = await found.chromium.launch({ executablePath: found.executablePath, args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'] })
})

after(async () => {
  await browser?.close()
  http?.closeAllConnections?.()
  if (http) await new Promise(resolve => http.close(resolve))
  if (vite) await vite.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
})

async function open() {
  const context = await browser.newContext({ viewport: { width: 390, height: 800 } })
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${origin}/picker`)
  const picker = async () => {
    await page.getByRole('button', { name: 'Add an existing chat' }).click({ timeout: 30000 })
    await page.getByRole('option', { name: /Trip budget/ }).waitFor()
  }
  return {
    page, picker,
    question: page.getByRole('alertdialog'),
    window: page.getByRole('dialog', { name: 'Add an existing chat' }),
    linked: () => page.evaluate(() => window.linked),
    focused: () => page.evaluate(() => document.activeElement.textContent),
  }
}

test('the Move question takes focus and answers, also after another question was once open', { skip }, async () => {
  const { page, picker, question, linked, focused } = await open()
  // An earlier question leaves its host in the page, which the picker blocks.
  await page.evaluate(() => window.askSomethingElse())
  await question.getByRole('button', { name: 'Cancel' }).click()
  await picker()
  for (const answer of ['Cancel', 'Move']) {
    await page.getByRole('option', { name: /Trip budget/ }).click()
    await question.getByText('It leaves Holidays.').waitFor()
    assert.equal(await focused(), 'Cancel')
    await question.getByRole('button', { name: answer }).click({ timeout: 5000 })
    await question.waitFor({ state: 'detached' })
    assert.deepEqual(await linked(), answer === 'Move' ? ['c1'] : [])
  }
  await page.getByRole('option', { name: /Trip budget/ }).getByText('Added').waitFor()
  await page.context().close()
})

test('Back answers the question first, then closes the picker, and moves nothing', { skip }, async () => {
  const { page, picker, question, window: dialog, linked } = await open()
  await picker()
  await page.keyboard.press('Enter')
  await question.waitFor()
  await page.evaluate(() => window.goBack())
  assert.equal(await question.count(), 0)
  assert.equal(await dialog.count(), 1)
  assert.equal(await page.evaluate(() => document.activeElement.getAttribute('aria-label')), 'Search your chats')
  await page.evaluate(() => window.goBack())
  assert.equal(await dialog.count(), 0)
  assert.deepEqual(await linked(), [])
  await page.context().close()
})

test('Enter picks only what is shown, and never while an input method is composing', { skip }, async () => {
  const { page, picker, linked } = await open()
  await picker()
  const field = page.getByRole('combobox')
  await field.fill('Seed')
  await field.evaluate(node => node.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true })))
  assert.deepEqual(await linked(), [])
  // A refresh that fails leaves the chats it had, still shown and still usable.
  await page.evaluate(async () => { window.failList = true; await window.client.refetchQueries({ queryKey: ['projects', 'linkable-chats'] }) })
  assert.equal(await page.getByRole('option').count(), 1)
  // With none to show, there is nothing to pick.
  await page.evaluate(() => window.client.resetQueries({ queryKey: ['projects', 'linkable-chats'] }))
  await page.getByText('Your chats could not be loaded.').waitFor()
  assert.equal(await page.getByRole('option').count(), 0)
  assert.equal(await field.getAttribute('aria-activedescendant'), null)
  await field.press('Enter')
  assert.deepEqual(await linked(), [])
  await page.evaluate(async () => { window.failList = false; await window.client.refetchQueries({ queryKey: ['projects', 'linkable-chats'] }) })
  await page.getByRole('option').waitFor()
  await field.press('Enter')
  await page.waitForFunction(() => window.linked.length === 1)
  assert.deepEqual(await linked(), ['c2'])
  await page.context().close()
})
