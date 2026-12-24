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

async function openPreview(html = SITE, entryPath = 'index.html') {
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
  }, { html: safeProjectHtmlDocument(html, 'personal', entryPath), sandbox: projectPreviewSandbox() })
  const frame = page.frameLocator('iframe')
  await frame.getByRole('link').first().waitFor()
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

const MENU = `<nav><a href="#menu">In a menu</a> <a href="about.html">Other page</a>
    <a href="#menu" id="own">Handled by the page</a></nav>
  <a href="#menu" onclick="event.stopImmediatePropagation()">Stops itself</a>
  <svg width="90" height="20"><a xlink:href="#menu"><text y="15">Drawing</text></a></svg>
  <a href="my page.html#menu">Same file</a> <a href="../my page.html#menu">Other folder</a>
  <script>
    document.querySelector('nav').onclick = event => event.stopPropagation()
    document.getElementById('own').onclick = event => { event.stopPropagation(); event.preventDefault(); document.title = 'own' }
  </script>
  <div style="height:3000px"></div><h2 id="menu">Menu</h2><div style="height:3000px"></div>`

for (const name of ['In a menu', 'Stops itself', 'Drawing', 'Same file']) {
  test(`a same-page link scrolls the preview: ${name}`, { skip }, async () => {
    const { page, frame, loads, inside } = await openPreview(MENU, 'site/my page.html')
    const steps = await page.evaluate(() => history.length)
    await frame.getByText(name, { exact: true }).click()
    await inside().waitForFunction(() => scrollY > 2000, null, { timeout: 5000 })
    assert.equal(await page.evaluate(() => history.length), steps)
    assert.deepEqual(loads, [])
    await page.close()
  })
}

test('a menu that stops its clicks never loads Möbius in the preview', { skip }, async () => {
  const { page, frame, loads, inside } = await openPreview(MENU, 'site/my page.html')
  for (const name of ['Other page', 'Other folder', 'Handled by the page']) {
    await frame.getByText(name, { exact: true }).click()
  }
  await inside().waitForFunction(() => document.title === 'own')
  assert.equal(await inside().evaluate(() => scrollY), 0)
  assert.deepEqual(loads, [])
  await page.close()
})
