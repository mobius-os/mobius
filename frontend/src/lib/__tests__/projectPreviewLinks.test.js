// Links inside an HTML preview, in Chromium: a srcDoc frame resolves them
// against the Möbius page around it, so an unhandled one would load Möbius
// (a link guest then sees "This session has ended") in place of the preview.
import test, { after, before } from 'node:test'
import assert from 'node:assert/strict'
import { findChromium } from './chromium.mjs'
import { projectPreviewSandbox, safeProjectHtmlDocument } from '../projectPreview.js'

const { skip, launch } = await findChromium('preview link checks')
let browser
before(async () => { if (launch) browser = await launch() })
after(() => browser?.close())

const SITE = `<a href="#menu">See the menu</a> <a href="#">Back to top</a>
  <a href="about.html">About</a> <a href="/">Home</a>
  <a href="#own" id="own">Handled by the page</a>
  <script>document.getElementById('own').onclick = event => { event.preventDefault(); document.title = 'own' }</script>
  <div style="height:3000px"></div><h2 id="menu">Menu</h2><div style="height:3000px"></div>`

async function openPreview() {
  const page = await browser.newPage()
  const loads = []
  await page.route('**/*', route => {
    loads.push(route.request().url())
    return route.fulfill({ contentType: 'text/html', body: '<h1>Möbius</h1>' })
  })
  await page.goto('https://mobius.invalid/projects/one')
  await page.evaluate(({ html, sandbox }) => {
    const frame = document.createElement('iframe')
    frame.setAttribute('sandbox', sandbox)
    frame.style.cssText = 'width:600px;height:400px'
    frame.srcdoc = html
    document.body.append(frame)
  }, { html: safeProjectHtmlDocument(SITE), sandbox: projectPreviewSandbox() })
  const frame = page.frameLocator('iframe')
  await frame.getByRole('link', { name: 'See the menu' }).waitFor()
  loads.length = 0
  const inside = () => page.frames()[1]
  return { page, frame, loads, inside }
}

test('a same-page link in a preview scrolls it, without a new Back step', { skip }, async () => {
  const { page, frame, loads, inside } = await openPreview()
  const steps = await page.evaluate(() => history.length)
  await frame.getByRole('link', { name: 'See the menu' }).click()
  await inside().waitForFunction(() => Math.abs(document.getElementById('menu').getBoundingClientRect().top) < 5)
  assert.equal(await inside().evaluate(() => document.querySelector(':target')?.id), 'menu')

  await frame.getByRole('link', { name: 'Back to top' }).evaluate(link => link.click())
  await inside().waitForFunction(() => scrollY === 0)
  // The same link works again after scrolling away.
  await frame.getByRole('link', { name: 'See the menu' }).press('Enter')
  await inside().waitForFunction(() => scrollY > 2000)
  assert.equal(await page.evaluate(() => history.length), steps)
  assert.deepEqual(loads, [])
  await page.close()
})

test('a link to another local page never loads Möbius in the preview', { skip }, async () => {
  const { page, frame, loads, inside } = await openPreview()
  for (const name of ['About', 'Home']) await frame.getByRole('link', { name }).click()
  await frame.getByRole('link', { name: 'Handled by the page' }).click()
  await inside().waitForFunction(() => document.title === 'own')
  assert.equal(await frame.getByRole('heading', { name: 'Menu' }).count(), 1)
  assert.deepEqual(loads, [])
  await page.close()
})
