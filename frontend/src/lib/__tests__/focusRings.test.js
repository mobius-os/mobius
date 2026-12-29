// Only a browser can reproduce :focus-visible changing without a focus move.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { findChromium } from './chromium.mjs'
import { installFocusRings } from '../focusRings.js'

const { skip, launch } = await findChromium('the shell focus ring test')

test('incidental keys leave clicked controls quiet; keyboard navigation still shows focus', { skip }, async t => {
  const browser = await launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ hasTouch: true })
  await page.setContent(`
    <style>:root { --accent: rebeccapurple }</style>
    <button class="settings-provider-summary">Provider</button>
    <div class="workspace__strip" role="tablist"><button class="shell__tab-open" role="tab">Tab</button></div>
    <input aria-label="Name">
    <div class="back-title"><button class="back-link">Projects</button></div>
  `)
  for (const file of ['index.css', 'components/SettingsView/SettingsView.css',
    'components/Shell/Shell.css', 'components/Shell/workspace.css', 'components/Projects/BackLink.css']) {
    await page.addStyleTag({ path: fileURLToPath(new URL('../../' + file, import.meta.url)) })
  }
  await page.evaluate(installFocusRings)
  const row = page.getByText('Provider')
  const tab = page.getByText('Tab')
  const strip = page.locator('.workspace__strip')
  const outline = node => node.evaluate(el => getComputedStyle(el).outlineStyle)
  const shadow = () => tab.evaluate(el => getComputedStyle(el).boxShadow)

  await row.click({ button: 'right' })
  for (const key of ['Escape', 'Shift', 'a']) {
    await page.keyboard.press(key)
    assert.ok(await row.evaluate(el => el === document.activeElement))
    assert.equal(await outline(row), 'none')
  }
  await page.keyboard.press('Tab')
  assert.notEqual(await shadow(), 'none')
  assert.equal(await outline(strip), 'solid')
  await page.keyboard.press('Shift+Tab')
  assert.equal(await outline(row), 'solid')

  await tab.click()
  await page.keyboard.press('Shift')
  assert.equal(await shadow(), 'none')
  assert.equal(await outline(strip), 'none')
  await page.keyboard.press('ArrowRight')
  assert.notEqual(await shadow(), 'none')
  assert.equal(await outline(strip), 'solid')

  await row.tap()
  await page.keyboard.press('Shift')
  assert.equal(await outline(row), 'none')
  await page.keyboard.press('Enter')
  assert.equal(await outline(row), 'solid')
  const input = page.getByRole('textbox')
  await input.click()
  assert.equal(await outline(input), 'solid')

  const back = page.getByText('Projects')
  const backRing = () => back.evaluate(el => getComputedStyle(el, '::before').outlineStyle)
  await back.click()
  await page.keyboard.press('Shift')
  assert.equal(await backRing(), 'none')
  await page.keyboard.press('Shift+Tab')
  await page.keyboard.press('Tab')
  assert.equal(await backRing(), 'solid')
})

const RING = '<style>:focus-visible { outline: 2px solid purple } [data-quiet-focus]:focus-visible { outline-style: none !important }</style>'
const CONTROLS = '<textarea></textarea><button id="other">Other</button><button id="row">Yesterday</button><button id="next">Next</button><select><option>A</select>'
const ringOn = (scope, selector) => scope.locator(selector).evaluate(el =>
  el === document.activeElement && getComputedStyle(el).outlineStyle !== 'none')

test('focus that navigation did not cause draws no ring', { skip }, async t => {
  const browser = await launch()
  t.after(() => browser.close())
  const open = async t => {
    const context = await browser.newContext()
    t.after(() => context.close())
    const page = await context.newPage()
    await page.setContent(RING + CONTROLS)
    await page.evaluate(installFocusRings)
    return page
  }
  const focusRow = page => page.evaluate(() => document.querySelector('#row').focus())

  for (const key of ['ArrowDown', 'End', 'PageDown', 'Shift', 'Escape']) {
    await t.test(`${key} after a click`, async t => {
      const page = await open(t)
      await page.click('#row')
      await page.keyboard.press(key)
      assert.equal(await ringOn(page, '#row'), false)
    })
  }
  await t.test('a key after picking a dropdown', async t => {
    const page = await open(t)
    await page.focus('select')
    await page.keyboard.press('Shift')
    assert.equal(await ringOn(page, 'select'), false)
  })
  await t.test('code moving focus after typing', async t => {
    const page = await open(t)
    await page.click('textarea')
    await page.keyboard.type('hi')
    await focusRow(page)
    assert.equal(await ringOn(page, '#row'), false)
  })
  await t.test('leaving the window with Shift down and returning', async t => {
    const page = await open(t)
    await page.click('#row')
    await page.keyboard.press('Shift')
    const session = await page.context().newCDPSession(page)
    await session.send('Emulation.setFocusEmulationEnabled', { enabled: false })
    const away = await page.context().newPage()
    await away.bringToFront()
    await page.waitForFunction(() => !document.hasFocus(), null, { polling: 50 })
    await page.bringToFront()
    await page.waitForFunction(() => document.hasFocus(), null, { polling: 50 })
    assert.equal(await ringOn(page, '#row'), false)
    // Alt+Tab can release Tab here once the window is back.
    await page.evaluate(() => document.querySelector('#row')
      .dispatchEvent(new KeyboardEvent('keyup', { key: 'Tab', bubbles: true })))
    assert.equal(await ringOn(page, '#row'), false)
  })
  await t.test('keyboard navigation still shows it, and focus it causes', async t => {
    const page = await open(t)
    await page.click('#other')
    await page.keyboard.press('Tab')
    assert.equal(await ringOn(page, '#row'), true)
    await page.evaluate(() => document.querySelector('#next').focus())
    assert.equal(await ringOn(page, '#next'), true)
  })
})

test('mini-app documents follow the same rule', { skip }, async t => {
  const browser = await launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.route('http://mobius.test/**', route => route.request().url().endsWith('/frame')
    ? route.fulfill({ path: fileURLToPath(new URL('../../../public/app-frame.html', import.meta.url)), contentType: 'text/html' })
    : route.fulfill({ contentType: 'text/html', body:
      `${RING}<button id="before">Before</button><iframe src="/frame"></iframe><button id="after">After</button>` }))
  await page.goto('http://mobius.test/')
  await page.evaluate(installFocusRings)
  const app = page.frameLocator('iframe')
  assert.equal(await app.locator('script[data-mobius-focus-rings]').textContent(), `(${installFocusRings})();`,
    'app-frame.html embeds the exact source of installFocusRings; copy it again after editing')
  await app.locator('#root').evaluate((root, html) => { root.innerHTML = html },
    '<style>:focus-visible { outline: 2px solid purple }</style>' + CONTROLS)

  await app.locator('#row').click()
  await page.keyboard.press('Shift')
  assert.equal(await ringOn(app, '#row'), false)

  await page.click('#after')
  await page.keyboard.press('Shift+Tab')
  assert.equal(await ringOn(app, 'select'), true, 'Tab from the shell into the app')
  await page.keyboard.press('Tab')
  assert.equal(await ringOn(page, '#after'), true, 'Tab from the app back to the shell')
})
