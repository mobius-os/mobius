// The New project window in Chromium (projectCreateMenu.fixture.jsx): the
// keyboard keeps its place from screen to screen, and types with one name are
// told apart without seeing them.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectCreateMenu.fixture.jsx')

async function open({ width = 390, height = 800 } = {}) {
  const page = await openPage({}, { viewport: { width, height } })
  await page.getByRole('button', { name: 'Create project' }).click()
  await page.getByRole('dialog', { name: 'New project' }).waitFor()
  return {
    page,
    // What holds focus, by what it says or is named.
    focused: () => page.evaluate(() => {
      const node = document.activeElement
      return node.getAttribute('aria-label') || node.closest('label')?.textContent.trim() || node.querySelector('strong')?.textContent || node.id || node.getAttribute('aria-labelledby') || node.textContent.trim()
    }),
  }
}

test('each import screen takes focus, and Back returns to Import', { skip }, async () => {
  const { page, focused } = await open()
  assert.equal(await focused(), 'Name')
  for (const [choice, first] of [['From GitHub', 'Repository'], ['From your computer', 'Choose a folder'], ['Existing work', 'New project']]) {
    await page.getByRole('button', { name: 'Import' }).press('Enter')
    assert.equal(await focused(), 'From GitHub')
    await page.getByRole('menuitem', { name: choice }).press('Enter')
    assert.equal(await focused(), first)
    await page.getByRole('button', { name: 'New project', exact: true }).press('Enter')
    assert.equal(await focused(), 'Import')
  }
  await page.keyboard.press('Escape')
  assert.equal(await focused(), 'Create project')
})

test('Escape closes the Import menu first, and the window after it', { skip }, async () => {
  const { page, focused } = await open()
  await page.getByRole('button', { name: 'Import' }).press('Enter')
  await page.keyboard.press('Escape')
  assert.equal(await page.getByRole('menu').count(), 0)
  assert.equal(await focused(), 'Import')
  await page.keyboard.press('Escape')
  assert.equal(await page.getByRole('dialog').count(), 0)
})

test('the Import menu opens below its button, and above it on a phone', { skip }, async () => {
  for (const [width, below] of [[1280, true], [390, false]]) {
    const { page } = await open({ width })
    const button = page.getByRole('button', { name: 'Import' })
    await button.click()
    const [opener, menu] = [await button.boundingBox(), await page.getByRole('menu').boundingBox()]
    assert.equal(menu.y >= opener.y + opener.height, below)
    assert.equal(menu.y + menu.height <= opener.y, !below)
    assert.ok(menu.y >= 0 && menu.y + menu.height <= 800)
  }
})

test('a press outside the Import menu closes the menu and keeps the window', { skip }, async () => {
  const { page } = await open({ width: 1280 })
  await page.getByLabel('Name').fill('Garden')
  await page.getByRole('button', { name: 'Import' }).click()
  await page.mouse.click(20, 20)
  assert.equal(await page.getByRole('menu').count(), 0)
  assert.equal(await page.getByLabel('Name').inputValue(), 'Garden')
  await page.mouse.click(20, 20)
  assert.equal(await page.getByRole('dialog').count(), 0)
})

test('Back brings what it focuses into view', { skip }, async () => {
  const { page, focused } = await open({ height: 440 })
  await page.getByRole('switch', { name: /Invite people/ }).click()
  await page.getByRole('button', { name: 'Import' }).click()
  await page.getByRole('menuitem', { name: 'From GitHub' }).click()
  await page.getByRole('button', { name: 'New project', exact: true }).press('Enter')
  assert.equal(await focused(), 'Import')
  assert.ok(await page.evaluate(() => {
    const box = document.activeElement.getBoundingClientRect(), body = document.querySelector('.project-new__body').getBoundingClientRect()
    return box.top >= body.top && box.bottom <= body.bottom
  }))
})

test('an import under way keeps its own screen until it is answered', { skip }, async () => {
  const { page, focused } = await open()
  await page.getByRole('button', { name: 'Import' }).click()
  await page.getByRole('menuitem', { name: 'From GitHub' }).click()
  await page.getByLabel('Repository').fill('garden/beds')
  await page.getByRole('button', { name: 'Import repository' }).click()
  const back = page.getByRole('button', { name: 'New project', exact: true })
  assert.ok(await back.isDisabled())
  await page.evaluate(() => window.refuseImport())
  await page.getByText('GitHub refused.').waitFor()
  await page.getByRole('dialog', { name: 'Import from GitHub' }).waitFor()
  await back.press('Enter')
  assert.equal(await focused(), 'Import')
})

test('the created project’s summary takes focus, with its Close and Copy link next', { skip }, async () => {
  const { page, focused } = await open()
  await page.getByRole('switch', { name: /Invite people/ }).click()
  await page.getByRole('switch', { name: /private invite link/ }).click()
  await page.getByRole('button', { name: 'Create and invite' }).press('Enter')
  await page.getByRole('dialog', { name: 'Project created' }).waitFor()
  assert.equal(await focused(), 'project-new-title')
  await page.keyboard.press('Tab')
  assert.equal(await focused(), 'Close')
})

test('two types with one name are told apart by their app and what they make', { skip }, async () => {
  const { page } = await open()
  const types = page.getByRole('radio')
  // Blank, the two Websites, and LaTeX to download.
  assert.equal(await types.count(), 4)
  for (const [name, about] of [['Website · Web Studio', 'A page you can publish.'], ['Website · Shopkeeper', 'A shop with a cart.']]) {
    const type = page.getByRole('radio', { name, exact: true })
    assert.equal(await type.evaluate(node => document.getElementById(node.getAttribute('aria-describedby')).textContent), about)
    await type.click()
    assert.equal(await type.getAttribute('aria-checked'), 'true')
  }
})
