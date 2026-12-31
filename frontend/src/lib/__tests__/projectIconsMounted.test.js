// Project icons in Chromium (projectIcons.fixture.jsx): the disc shows on a
// selected search result, and a color is offered only where the icon would show it.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectIcons.fixture.jsx')

// How far the disc stands out from what is behind it: the largest difference
// in any color channel (0–255), once every layer under each is painted.
const discContrast = icon => icon.evaluate(node => {
  const canvas = document.createElement('canvas').getContext('2d', { willReadFrequently: true })
  const painted = element => {
    const layers = []
    for (let at = element; at; at = at.parentElement) layers.unshift(getComputedStyle(at).backgroundColor)
    for (const color of layers) { canvas.fillStyle = color; canvas.fillRect(0, 0, 1, 1) }
    return [...canvas.getImageData(0, 0, 1, 1).data]
  }
  const behind = painted(node.parentElement)
  return Math.max(...painted(node).map((value, channel) => Math.abs(value - behind[channel])))
})

for (const theme of ['dark', 'light']) {
  test(`the disc stands out on a selected search result, ${theme}`, { skip }, async () => {
    const page = await open({ surface: 'search', theme }, { viewport: { width: 1000, height: 700 } })
    await page.getByRole('combobox').fill('Atlas')
    for (const name of ['Atlas field notes', 'Atlas landing page']) {
      const row = page.getByRole('option', { name })
      await row.focus()
      await page.waitForFunction(node => node.getAttribute('aria-selected') === 'true', await row.elementHandle())
      assert.ok(await discContrast(row.locator('.project-identity-icon--disc')) >= 12, name)
    }
  })
}

test('a project showing its app’s own icon is not offered a color it would not show', { skip }, async () => {
  const page = await open({ surface: 'list' }, { viewport: { width: 1000, height: 700 } })
  const colors = page.getByRole('group', { name: 'Project color' })
  const openMenu = async name => {
    await page.locator('.projects-collection__row', { hasText: name }).hover()
    await page.getByRole('button', { name: `Actions for ${name}` }).click()
  }
  await openMenu('Atlas Guide')
  await page.getByRole('menuitem', { name: 'Rename' }).waitFor()
  assert.equal(await colors.count(), 0)
  await page.keyboard.press('Escape')
  await openMenu('Atlas landing page')
  await colors.waitFor()
})
