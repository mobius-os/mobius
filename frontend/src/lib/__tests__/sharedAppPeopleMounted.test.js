// A shared app's people and the shared menu row, in Chromium
// (sharedAppPeople.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('sharedAppPeople.fixture.jsx')

async function openPeople(context = {}) {
  const page = await open({ show: 'people' }, context)
  page.setDefaultTimeout(5000)
  await page.getByText('People · 2').click()
  return page
}

test('a role is picked from the menu, and removing someone asks first', { skip }, async () => {
  const page = await openPeople()
  await page.getByRole('button', { name: 'Role for Ben: Can edit' }).press('Enter')
  await page.getByRole('menuitemradio', { name: 'Can view' }).click()
  await page.getByRole('button', { name: 'Role for Ben: Can view' }).waitFor()
  await page.getByRole('button', { name: 'Remove Ben' }).click()
  await page.getByText('Remove Ben from this app?').waitFor()
  const member = '/api/shared-apps/seeds/members/m1'
  assert.deepEqual(await page.evaluate(() => window.requests), [['PATCH', member, { role: 'viewer' }]])
  await page.getByRole('button', { name: 'Remove', exact: true }).click()
  await page.getByText('People · 1').waitFor()
  assert.equal((await page.evaluate(() => window.requests)).at(-1)[0], 'DELETE')
})

test('the list shows the whole focus ring of a role at its edge', { skip }, async () => {
  const page = await openPeople()
  const role = page.getByRole('button', { name: /^Role for Ben/ })
  await role.focus()
  const [ring, list] = await role.evaluate(node => {
    const box = node.getBoundingClientRect()
    const style = getComputedStyle(node)
    return [box.right + parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset), node.closest('ul').getBoundingClientRect().right]
  })
  assert.ok(ring <= list, `${ring} > ${list}`)
})

test('a chat reply’s menu keeps its own rows whichever stylesheet comes first', { skip }, async () => {
  for (const [hasTouch, height] of [[false, '36px'], [true, '44px']]) {
    const page = await open({ show: 'reply' }, { viewport: { width: 1000, height: 700 }, hasTouch, isMobile: hasTouch })
    await page.getByRole('button', { name: 'More for this reply' }).click()
    const row = await page.getByRole('menuitem', { name: 'Save as a note' }).evaluate(node => {
      const { fontSize, minHeight, padding } = getComputedStyle(node)
      return { fontSize, minHeight, padding }
    })
    assert.deepEqual(row, { fontSize: '14px', minHeight: height, padding: '6px 12px 6px 8px' })
  }
})
