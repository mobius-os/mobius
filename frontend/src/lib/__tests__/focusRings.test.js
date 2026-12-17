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
    <div class="workspace__strip"><button class="shell__tab-open">Tab</button></div>
    <input aria-label="Name">
  `)
  for (const file of ['index.css', 'components/SettingsView/SettingsView.css',
    'components/Shell/Shell.css', 'components/Shell/workspace.css']) {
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
})
