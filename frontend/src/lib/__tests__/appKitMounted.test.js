// @mobius/ui overlays in Chromium (appKit.fixture.jsx): the shell's Back, focus
// after a dialog, a menu inside a popover, a long press, parts that stay inside the frame,
// toasts somebody is reading, and content at phone width.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('appKit.fixture.jsx')
const viewport = { width: 390, height: 700 }
const focused = page => page.evaluate(() => document.activeElement.getAttribute('aria-label') || document.activeElement.textContent.trim())
const settled = page => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
const dialogs = page => page.locator('dialog[open]').count()

test('Back closes an open dialog, and a dialog that must stay takes the next Back too', { skip }, async () => {
  const page = await open({ case: 'back' }, { viewport })
  const back = async () => { await page.evaluate(() => window.back()); await settled(page) }
  assert.equal(await page.evaluate(() => window.backTargets()), 0)
  await page.getByRole('button', { name: 'Open' }).click()
  assert.equal(await page.evaluate(() => window.backTargets()), 1)
  await back()
  assert.equal(await dialogs(page), 0)
  assert.equal(await page.evaluate(() => window.backTargets()), 0)
  await page.getByRole('button', { name: 'Open' }).click()
  await page.getByRole('button', { name: 'Cancel' }).click()
  assert.equal(await page.evaluate(() => window.backTargets()), 0)

  const busy = await open({ case: 'back', dismissible: 'no' }, { viewport })
  await busy.getByRole('button', { name: 'Open' }).click()
  for (let i = 0; i < 2; i++) {
    await busy.evaluate(() => window.back())
    await settled(busy)
    assert.equal(await dialogs(busy), 1)
    assert.equal(await busy.evaluate(() => window.backTargets()), 1)
  }
})

test('Back goes to the question that Back opened, wherever it is placed', { skip }, async () => {
  for (const place of ['inside', 'before', 'after']) {
    const page = await open({ case: 'discard', place }, { viewport })
    const back = async () => { await page.evaluate(() => window.back()); await settled(page) }
    await page.getByRole('button', { name: 'Open' }).click()
    for (const answer of [back, () => page.getByRole('button', { name: 'Cancel' }).click()]) {
      await back()
      assert.equal(await dialogs(page), 2, `${place}: Back asks`)
      await answer()
      await settled(page)
      assert.equal(await dialogs(page), 1, `${place}: the question closes, the sheet stays`)
      assert.equal(await page.evaluate(() => window.backTargets()), 1, place)
    }
    await back()
    assert.equal(await dialogs(page), 2, `${place}: Back still asks after Cancel`)
    assert.deepEqual(await page.evaluate(() => window.log), [], place)
  }
})

test('a closed dialog gives focus back, unless the app moved it on', { skip }, async () => {
  const page = await open({ case: 'save' }, { viewport })
  await page.getByRole('button', { name: 'Open' }).click()
  await page.keyboard.press('Escape')
  await settled(page)
  assert.equal(await focused(page), 'Open')
  await page.getByRole('button', { name: 'Open' }).click()
  await page.getByRole('button', { name: 'Save' }).click()
  await settled(page)
  assert.equal(await focused(page), 'Next')
})

test('a menu inside a popover works, and a tooltip keeps its button\'s ref', { skip }, async () => {
  const page = await open({ case: 'menu' }, { viewport })
  const button = page.getByRole('button', { name: 'Open' })
  await button.click()
  const panel = await page.getByRole('dialog', { name: 'Panel' }).boundingBox()
  const anchor = await button.boundingBox()
  assert.ok(panel.y >= anchor.y + anchor.height && panel.y < anchor.y + anchor.height + 20, 'opens at the button')
  await page.getByRole('button', { name: 'More' }).click()
  await page.getByRole('menuitem', { name: 'Rename' }).click()
  assert.deepEqual(await page.evaluate(() => window.log), ['rename'])
  assert.equal(await page.getByRole('dialog', { name: 'Panel' }).count(), 1)
  await page.mouse.click(300, 600)
  assert.deepEqual(await page.evaluate(() => window.log), ['rename', 'outside'])
})

test('a tooltip stands by its button inside the frame, and a panel that grows stays in it', { skip }, async () => {
  const page = await open({ case: 'edges' }, { viewport })
  const tip = async name => {
    const button = await page.getByRole('button', { name }).boundingBox()
    await page.getByRole('button', { name }).hover()
    const box = await page.getByRole('tooltip').boundingBox()
    assert.ok(box.x >= 8 && box.x + box.width <= viewport.width - 8, `${name} fits across`)
    assert.ok(Math.abs(box.x + box.width / 2 - button.x - button.width / 2) < 12, `${name} is at its button`)
    await page.mouse.move(200, 300)
    return box.y > button.y ? 'below' : 'above'
  }
  assert.equal(await tip('Add'), 'below')
  assert.equal(await tip('Send'), 'above')
  assert.equal(await page.getByRole('button', { name: 'Add' }).getAttribute('title'), '')
  await page.getByRole('button', { name: 'Open' }).click()
  await page.evaluate(() => window.grow())
  await settled(page)
  const box = await page.getByRole('dialog', { name: 'Panel' }).boundingBox()
  assert.ok(box.height > 200 && box.y >= 8 && box.y + box.height <= viewport.height - 8)
})

test('a long press opens the menu without also pressing the row', { skip }, async () => {
  const page = await open({ case: 'press' }, { viewport, hasTouch: true })
  const touch = await page.context().newCDPSession(page)
  const row = await page.getByRole('button', { name: 'Row' }).boundingBox()
  const finger = (type, ...touchPoints) => touch.send('Input.dispatchTouchEvent', { type, touchPoints })
  await finger('touchStart', { x: row.x + 40, y: row.y + 20 })
  await page.getByRole('menuitem', { name: 'Rename' }).waitFor()
  await finger('touchEnd')
  await settled(page)
  assert.deepEqual(await page.evaluate(() => window.log), [])
  await page.getByRole('menuitem', { name: 'Rename' }).tap()
  await page.getByRole('button', { name: 'Row' }).tap()
  assert.deepEqual(await page.evaluate(() => window.log), ['rename', 'row'])
})

test('a toast stays while it is read or focused, and leaves once nobody is there', { skip }, async () => {
  const page = await open({ case: 'toasts' }, { viewport })
  page.setDefaultTimeout(5000)
  const texts = () => page.locator('.m-toast__text').allTextContents()
  const gone = () => page.waitForFunction(() => !document.querySelector('.m-toast'), null, { timeout: 4000 })
  await page.evaluate(() => window.show('First', { timeout: 1000 }))
  await page.locator('.m-toast').hover()
  // One that arrives under the pointer is held as well.
  await page.evaluate(() => window.show('Second', { timeout: 300 }))
  await page.waitForTimeout(1100)
  assert.deepEqual(await texts(), ['First', 'Second'])
  await page.mouse.move(5, 5)
  await gone()
  // A fourth toast pushes out the focused first one, which says no blur.
  await page.evaluate(() => ['A', 'B', 'C'].forEach(text => window.show(text, { timeout: 1000 })))
  await page.getByRole('button', { name: 'Dismiss' }).first().focus()
  await page.waitForTimeout(1100)
  assert.deepEqual(await texts(), ['A', 'B', 'C'])
  await page.evaluate(() => window.show('D', { timeout: 300 }))
  await gone()
  await page.evaluate(() => window.show(`Could not open https://example.org/${'a'.repeat(120)}`, { action: { label: 'Undo' } }))
  const [text, undo] = [await page.locator('.m-toast__text').evaluate(el => [el.scrollWidth, el.clientWidth]), await page.getByRole('button', { name: 'Undo' }).boundingBox()]
  assert.ok(text[0] <= text[1], 'a long link wraps')
  assert.ok(undo.x + undo.width < viewport.width)
})

test('content keeps its words, its pictures\' stand-ins and the app in place on a phone', { skip }, async () => {
  const page = await open({ case: 'content', nav: '1' }, { viewport })
  const size = selector => page.locator(selector).first().evaluate(el => ({ width: el.clientWidth, scroll: el.scrollWidth, height: el.offsetHeight }))
  const table = await size('.m-table-wrap')
  assert.ok(table.scroll > table.width, 'a wide table scrolls')
  assert.ok((await size('.m-table td')).height < 50, 'and its words stay whole')
  const top = () => page.locator('.m-bottom-nav').evaluate(el => el.getBoundingClientRect().top)
  const before = await top()
  await page.evaluate(() => document.querySelectorAll('.m-table-wrap')[1].scrollIntoView())
  assert.equal(await top(), before)
  assert.ok((await size('.m-bottom-nav')).height <= 56, 'the bar keeps to the room left for it')
  assert.ok((await size('.m-file__text')).width > 180)
  assert.ok((await size('.m-code .m-btn')).height < 40)
  await page.waitForFunction(() => !document.querySelector('.m-app__body img'))
  assert.deepEqual(await page.locator('.m-file__thumb').allTextContents(), ['pdf', 'png', ''])
  assert.equal(await page.locator('.m-file__thumb svg').count(), 1)
  assert.equal(await page.locator('.m-avatar').textContent(), 'AL')
  assert.equal(await page.getByRole('progressbar', { name: 'Unknown' }).getAttribute('aria-valuenow'), null)
  assert.equal(await page.getByRole('progressbar', { name: 'Half' }).getAttribute('aria-valuenow'), '50')
})
