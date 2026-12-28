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
  const inside = () => page.frames()[1]
  // Chrome runs the page before the frame has a size or gets the mouse. Until
  // then nothing scrolls, and a click lands on the page around the frame.
  await inside().evaluate(() => addEventListener('mousemove', () => { window.mouseArrived = true }, { once: true }))
  for (let moves = 0; !await inside().evaluate(() => window.mouseArrived); moves++) {
    assert.ok(moves < 500, 'the preview frame never got the mouse')
    await page.mouse.move(100 + moves % 2, 100)
  }
  loads.length = 0
  return { page, frame, loads, inside }
}

// Says where the frame ended up, so a lost scroll is told from Möbius loading.
const waitForMenu = ({ loads, inside }) => inside().waitForFunction(() => scrollY > 2000, null, { timeout: 5000 })
  .catch(error => assert.fail(`${error.message} at ${inside().url()}, loads: ${loads}`))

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
    await waitForMenu({ loads, inside })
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

const STOPPERS = `<a href="#menu" id="link">On the link</a> <nav><a href="#menu">On the menu</a></nav>
  <p><a href="#menu">On the page</a></p>
  <script>
    let handled = 0
    for (const [node, name] of [[document.getElementById('link'), 'On the link'], [document.querySelector('nav'), 'On the menu'], [document, 'On the page']]) {
      node.addEventListener('click', event => { if (event.target.textContent === name) event.stopPropagation() })
      node.addEventListener('click', event => {
        if (event.target.textContent !== name || event.defaultPrevented) return
        event.preventDefault()
        document.title = 'handled ' + ++handled
      })
    }
  </script>
  <div style="height:3000px"></div><h2 id="menu">Menu</h2>`

test('a page that stops a click in one listener can still cancel it in the next', { skip }, async () => {
  const { page, frame, loads, inside } = await openPreview(STOPPERS)
  for (const name of ['On the link', 'On the menu', 'On the page']) await frame.getByText(name, { exact: true }).click()
  assert.equal(await inside().evaluate(() => document.title), 'handled 3')
  assert.equal(await inside().evaluate(() => scrollY), 0)
  assert.deepEqual(loads, [])
  await page.close()
})

for (const [how, script] of [
  ['with cancelBubble', "document.links[0].onclick = event => { event.cancelBubble = true }"],
  ['on the window', "addEventListener('click', event => event.stopPropagation(), true)"],
  ['when a script clicks the link', "document.links[0].onclick = event => event.stopPropagation()"],
]) {
  test(`a click stopped ${how} still stays in the preview`, { skip }, async () => {
    const { page, frame, loads, inside } = await openPreview(`<a href="#menu">In a menu</a>
      <div style="height:3000px"></div><h2 id="menu">Menu</h2><script>${script}</script>`)
    const link = frame.getByText('In a menu')
    await (how.includes('script') ? link.evaluate(node => node.click()) : link.click())
    await waitForMenu({ loads, inside })
    assert.deepEqual(loads, [])
    await page.close()
  })
}

for (const stop of ['', 'event.stopPropagation()']) {
  test(`a control inside a link still works when its click is ${stop ? 'stopped' : 'left alone'}`, { skip }, async () => {
    const { page, frame, loads, inside } = await openPreview(`<a href="#menu">
        <span onclick="${stop}">
          <input type="checkbox" id="check"> <input type="radio" id="radio">
          <label id="label">Tick <input type="checkbox"></label>
        </span></a>
      <details onclick="${stop}"><summary id="summary">More</summary>Text</details>
      <a href="#menu"><details id="inner"><summary onclick="${stop}">More inside</summary>Text</details></a>
      <a href="#menu" id="plain"><button onclick="${stop}">Button</button></a>
      <a href="about.html"><input onclick="${stop}" id="field"></a>
      <div style="height:3000px"></div><h2 id="menu">Menu</h2>
      <script>let changes = 0; addEventListener('change', () => { document.title = 'changes ' + ++changes })</script>`)
    for (const id of ['check', 'radio', 'label']) await frame.locator(`#${id}`).click({ position: { x: 5, y: 8 } })
    await frame.getByText('More inside').click()
    assert.equal(await inside().evaluate(() => document.title), 'changes 3')
    assert.equal(await inside().evaluate(() => document.getElementById('inner').open), true)
    assert.equal(await inside().evaluate(() => scrollY), 0)
    // The browser follows the link for these, so the preview has to step in.
    await frame.locator('#field').click()
    await frame.getByRole('button').click()
    await waitForMenu({ loads, inside })
    assert.deepEqual(loads, [])
    await page.close()
  })
}

test("a link with the file's own name is recognised however it is spelled", { skip }, async () => {
  const cases = [
    ['menu & drinks.html', 'menu & drinks.html#menu', true],
    ['menu & drinks.html', 'menu%20%26%20drinks.html#menu', true],
    ['a+b,c=d@e;f$[1].html', 'a+b,c=d@e;f$[1].html#menu', true],
    ['café.html', 'caf%C3%A9.html#menu', true],
    ['menu.html', 'menu.html?day=1#menu', false],
    ['100%.html', '100%.html#menu', false],
    ['site/menu.html', '../menu.html#menu', false],
  ]
  for (const [file, href, scrolls] of cases) {
    const { page, frame, loads, inside } = await openPreview(`<a href="${href}">Link</a>
      <div style="height:3000px"></div><h2 id="menu">Menu</h2>`, file)
    await frame.getByRole('link').click()
    if (scrolls) await waitForMenu({ loads, inside })
    else assert.equal(await inside().evaluate(() => scrollY), 0, href)
    assert.deepEqual(loads, [], href)
    await page.close()
  }
})
