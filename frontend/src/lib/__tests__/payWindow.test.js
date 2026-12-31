// The Pay sheet while the balance changes under it, in Chromium: which button
// a held key presses, and where the focus goes, only a browser decides.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../components/ChatView/__tests__/mountedShellHarness.js'
import { PRESS_ARM_MS } from '../creditsPayment.js'

const shell = await mountedShell(() => '../../../lib/__tests__/payWindow.fixture.jsx', 'the Pay sheet test')
const { skip } = shell
const RICH = { currency: 'gbp', available_micro: 9_000_000, available: '9.00' }

async function open(t) {
  const page = await shell.browser.newPage()
  t.after(() => page.close())
  await page.goto(`${shell.origin}/shell/`)
  await page.getByRole('button', { name: 'Add credits' }).waitFor()
  return page
}
const pay = page => page.getByRole('button', { name: 'Pay 400 credits' })
const armed = async page => {
  await page.waitForTimeout(PRESS_ARM_MS)
  await page.waitForFunction(() => !document.querySelector('.app-consent__actions [aria-disabled="true"]'))
}

for (const key of ['Space', 'Enter']) {
  test(`${key} held on Add credits never pays when the balance arrives`, { skip }, async t => {
    const page = await open(t)
    await page.getByRole('button', { name: 'Add credits' }).focus()
    await page.keyboard.down(key)
    await page.evaluate(balance => window.readBalance(balance), RICH)
    await pay(page).waitFor()
    await armed(page)
    // A held key repeats, and then comes up.
    await page.keyboard.down(key)
    await page.keyboard.up(key)
    assert.deepEqual((await page.evaluate(() => window.presses)).filter(name => name !== 'add'), [])
    assert.ok(await page.evaluate(() => document.activeElement.getAttribute('role') === 'dialog'))

    // A fresh press on Pay itself still pays, once.
    await pay(page).focus()
    await page.keyboard.press(key)
    assert.equal((await page.evaluate(() => window.presses)).filter(name => name === 'pay').length, 1)
  })
}

test('a failed read after a low balance lets Pay ask again', { skip }, async t => {
  const page = await open(t)
  await page.evaluate(() => window.readBalance(null))
  await armed(page)
  await pay(page).click()
  assert.deepEqual(await page.evaluate(() => window.presses), ['pay'])
})

test('a dispute settled elsewhere is found by checking again, and paying takes a fresh press', { skip }, async t => {
  const page = await open(t)
  await page.evaluate(balance => window.readBalance({ ...balance, restriction: 'disputed' }), RICH)
  await page.getByText('is being disputed').waitFor()
  assert.ok(await pay(page).isDisabled())
  const again = page.getByRole('button', { name: 'Check again' })
  const reads = await page.evaluate(() => window.reads)
  await again.click()
  await page.waitForFunction(count => window.reads > count, reads)
  await again.waitFor()
  assert.ok(await pay(page).isDisabled()) // nothing changed yet

  await page.evaluate(balance => { window.balance = balance }, RICH)
  await again.focus()
  await page.keyboard.down('Enter')
  await page.getByText('You have 9,000 credits to spend in apps.').waitFor()
  assert.equal(await again.count(), 0)
  await armed(page)
  await page.keyboard.down('Enter')
  await page.keyboard.up('Enter')
  assert.deepEqual(await page.evaluate(() => window.presses), [])
  await pay(page).click()
  assert.deepEqual(await page.evaluate(() => window.presses), ['pay'])
})
