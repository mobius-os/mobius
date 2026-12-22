// The New project window in Chromium (projectCreateMenu.fixture.jsx): the
// keyboard keeps its place from screen to screen, and types with one name are
// told apart without seeing them.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectCreateMenu.fixture.jsx')

async function open() {
  const page = await openPage({}, { viewport: { width: 390, height: 800 } })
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

test('each screen takes focus, and Back returns to the choice that opened it', { skip }, async () => {
  const { page, focused } = await open()
  assert.equal(await focused(), 'Name')
  await page.getByRole('button', { name: 'Start from GitHub or files…' }).press('Enter')
  assert.equal(await focused(), 'From GitHub')
  for (const [choice, first] of [['From GitHub', 'Repository'], ['From your computer', 'Choose a folder'], ['Existing work', 'Back']]) {
    await page.getByRole('button', { name: choice }).press('Enter')
    assert.equal(await focused(), first)
    await page.getByRole('button', { name: 'Back', exact: true }).press('Enter')
    assert.equal(await focused(), choice)
  }
  await page.getByRole('button', { name: 'New project', exact: true }).press('Enter')
  assert.equal(await focused(), 'Start from GitHub or files…')
  await page.keyboard.press('Escape')
  assert.equal(await focused(), 'Create project')
})

test('the created project’s summary takes focus, with its Close and Copy link next', { skip }, async () => {
  const { page, focused } = await open()
  await page.getByRole('switch', { name: /Invite collaborators/ }).click()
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
  assert.equal(await types.count(), 3)
  for (const [name, about] of [['Website · Web Studio', 'A page you can publish.'], ['Website · Shopkeeper', 'A shop with a cart.']]) {
    const type = page.getByRole('radio', { name, exact: true })
    assert.equal(await type.evaluate(node => document.getElementById(node.getAttribute('aria-describedby')).textContent), about)
    await type.click()
    assert.equal(await type.getAttribute('aria-checked'), 'true')
  }
})
