// A project's ••• menu in the Projects list, in Chromium
// (projectDirectoryActions.fixture.jsx): the keyboard keeps its place when the
// menu closes, and deleting never takes it from where the person went on.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectDirectoryActions.fixture.jsx')

async function open() {
  const page = await openPage({}, { viewport: { width: 1280, height: 800 } })
  page.setDefaultTimeout(5000)
  const options = page.getByRole('button', { name: 'Actions for Garden' })
  return {
    page,
    row: page.locator('.projects-collection__row').filter({ hasText: 'Garden' }),
    focused: () => page.evaluate(() => document.activeElement.getAttribute('aria-label') || document.activeElement.tagName),
    // The pointer rests off the row, where the button is not shown.
    openMenu: async () => { await options.click(); await page.mouse.move(640, 780) },
    // Deletes Garden, up to the server's answer.
    startDelete: async () => {
      await page.getByRole('menuitem', { name: 'Delete project' }).click()
      await page.getByRole('button', { name: 'Delete', exact: true }).click()
      await page.waitForFunction(() => window.settleDelete)
    },
  }
}

test('however the menu closes, focus returns to the button that opened it', { skip }, async () => {
  const { page, openMenu, focused } = await open()
  for (const key of ['Escape', 'Tab']) {
    await openMenu()
    await page.keyboard.press(key)
    await page.getByRole('menu').waitFor({ state: 'detached' })
    assert.equal(await focused(), 'Actions for Garden', key)
  }
  await openMenu()
  await page.getByRole('menuitem', { name: 'Delete project' }).click()
  await page.getByRole('button', { name: 'Cancel' }).click()
  await page.getByText('Delete “Garden”?').waitFor({ state: 'detached' })
  assert.equal(await focused(), 'Actions for Garden', 'Cancel')
})

test('a delete that fails says why on the row and leaves the typing alone', { skip }, async () => {
  const { page, row, openMenu, startDelete } = await open()
  await openMenu()
  await startDelete()
  await row.getByText('Deleting…').waitFor()
  const search = page.getByPlaceholder(/Search/)
  await search.click()
  await page.keyboard.type('gar')
  await page.evaluate(() => window.settleDelete('The project agent is still working. Stop it and try again.'))
  await row.getByRole('alert').getByText('The project agent is still working. Stop it and try again.').waitFor()
  await page.keyboard.type('den')
  assert.equal(await search.inputValue(), 'garden')
  assert.equal(await page.getByRole('menu').count(), 0)
  assert.deepEqual(await page.evaluate(() => window.colored), [])
})

test('while a project is being deleted its menu says so and still closes', { skip }, async () => {
  const { page, row, openMenu, startDelete } = await open()
  await openMenu()
  await startDelete()
  await openMenu()
  assert.equal(await page.getByRole('menuitem', { name: 'Deleting…' }).isDisabled(), true)
  await page.keyboard.press('Escape')
  await page.getByRole('menu').waitFor({ state: 'detached' })
  await page.evaluate(() => window.settleDelete())
  await row.waitFor({ state: 'detached' })
})
