// Typing in a project's file as it grows long, in Chromium
// (projectToolbar.fixture.jsx): the editor in use stays, whatever the size.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectToolbar.fixture.jsx')
const WINDOW_CHARS = 200_000
const rows = count => 11 + 803 * count // The fixture's table, that many whole rows long.
const show = (text, chars) => open({ show: 'editor', width: 1000, text, chars })
const press = (page, name) => page.getByRole('button', { name, exact: true }).click()
const edit = page => page.getByRole('button', { name: 'Edit', exact: true })

for (const [name, view] of [['plan.txt', 'Code'], ['plan.md', 'Code'], ['plan.md', 'Preview'], ['plan.html', 'Preview']]) {
  test(`typing past the size of a long file keeps the editor of ${name} open (${view})`, { skip }, async () => {
    const page = await show(name, WINDOW_CHARS - 5)
    await edit(page).click()
    if (view === 'Preview') await press(page, 'Preview')
    await page.locator('.cm-line').first().click()
    await page.keyboard.press('End')
    await page.keyboard.type(' and a longer sentence')
    await page.waitForTimeout(300)
    assert.equal(await page.locator('.cm-line').first().textContent(), 'day,loaves and a longer sentence')
    assert.equal(await page.locator('.cm-content').evaluate(node => node === document.activeElement), true)
  })
}

test('typing past the size of a long file keeps its table open', { skip }, async () => {
  const page = await show('plan.csv', WINDOW_CHARS - 5)
  await edit(page).click()
  await press(page, 'Preview')
  await page.getByLabel('Column 2 heading').click()
  await page.keyboard.press('End')
  await page.keyboard.type(' baked today')
  assert.equal(await page.getByLabel('Column 2 heading').inputValue(), 'loaves baked today')
})

for (const typing of [false, true]) {
  test(`a table open for editing goes on as text when someone else makes its file long${typing ? ', with the typing not saved yet' : ''}`, { skip }, async () => {
    const page = await show('plan.csv', rows(6))
    await edit(page).click()
    await press(page, 'Preview')
    if (typing) {
      await page.getByLabel('Column 2 heading').click()
      await page.keyboard.press('End')
      await page.keyboard.type(' baked today')
    }
    await page.evaluate(chars => window.changeElsewhere(chars), rows(1_100))
    await page.locator('.cm-line', { hasText: typing ? 'day,loaves baked today' : 'day,loaves' }).waitFor()
    assert.equal(await page.locator('.project-sheet').count(), 0)
    // Once it is text it stays text, also when someone else shortens it.
    await page.evaluate(chars => window.changeElsewhere(chars), rows(6))
    await page.waitForTimeout(500)
    assert.equal(await page.locator('.cm-content').count(), 1)
  })
}

test('a small change by someone else keeps a table open for editing', { skip }, async () => {
  const page = await show('plan.csv', rows(6))
  await edit(page).click()
  await press(page, 'Preview')
  await page.evaluate(chars => window.changeElsewhere(chars), rows(9))
  await page.waitForFunction(() => document.querySelectorAll('.project-sheet input').length > 16)
})

test('unsaved typing in a long table comes back as text, not as one input per cell, after another file was edited', { skip }, async () => {
  const page = await open({ show: 'editor', width: 1000, text: 'plan.csv', chars: WINDOW_CHARS + 5, beside: 'short.txt' })
  await edit(page).click()
  await page.locator('.cm-line').first().click()
  await page.keyboard.press('End')
  await page.keyboard.type(' baked today')
  await page.evaluate(() => window.showFile('notes/short.txt'))
  await edit(page).click()
  await page.locator('.cm-line', { hasText: 'Plant beans.' }).waitFor()
  await page.evaluate(() => window.showFile('notes/plan.csv'))
  await page.locator('.cm-line', { hasText: 'day,loaves baked today' }).waitFor()
  assert.equal(await page.locator('.project-sheet').count(), 0)
})

test('a long file can be edited, and one too long to edit says so', { skip }, async () => {
  const page = await show('plan.md', WINDOW_CHARS + 5)
  await press(page, 'Code')
  await page.getByText(/^Large file — showing lines 1–[\d,]+ of [\d,]+\. Edit or download to see all of it\.$/).waitFor()
  await edit(page).click()
  await page.locator('.cm-content').waitFor()

  const huge = await show('plan.md', 2 * 1024 * 1024 + 1)
  await huge.getByText('This file is too large to edit here.', { exact: false }).waitFor()
  assert.equal(await edit(huge).count(), 0)
  await press(huge, 'Code')
  await huge.getByText(/It is too large to edit here\. Download to see all of it\.$/).waitFor()
})
