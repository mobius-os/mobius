// A phone's artifact rows in Chromium (projectArtifactRows.fixture.jsx): the
// actions menu stays in view and works from the keyboard, results that share
// a name are told apart, and every row has the list's full width.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectArtifactRows.fixture.jsx')

async function open({ width = 390, height = 330 } = {}) {
  const page = await openPage({ width, height }, { viewport: { width: Math.max(width, 390), height: 700 } })
  await page.getByRole('button', { name: 'Open Paper' }).waitFor()
  return {
    page,
    menuOf: name => page.getByRole('button', { name: `Actions for ${name}`, exact: true }),
    focused: () => page.evaluate(() => document.activeElement.getAttribute('aria-label') || document.activeElement.textContent.trim()),
    // Whether the open menu, and each of its rows, is inside the list's visible part.
    menuInView: () => page.evaluate(() => {
      const area = document.querySelector('.project-workspace__results').getBoundingClientRect()
      return [document.querySelector('.m-menu'), ...document.querySelectorAll('.m-menu__row')].every(node => {
        const box = node.getBoundingClientRect()
        return box.top >= area.top && box.bottom <= area.bottom
      })
    }),
  }
}

test('the menu opens below its button, above it at the end of the list, and never past the list', { skip }, async () => {
  const { page, menuOf, menuInView } = await open()
  const side = name => menuOf(name).evaluate(button => document.querySelector('.m-menu').getBoundingClientRect().top > button.getBoundingClientRect().top ? 'below' : 'above')
  await menuOf('main (draft/main.tex)').click()
  assert.equal(await side('main (draft/main.tex)'), 'below')
  assert.ok(await menuInView())
  await page.keyboard.press('Escape')
  await page.evaluate(() => { const list = document.querySelector('.project-workspace__results'); list.scrollTop = list.scrollHeight })
  await menuOf('Paper').click()
  assert.equal(await page.getByRole('menuitem').count(), 4)
  assert.equal(await side('Paper'), 'above')
  assert.ok(await menuInView())
  // Where neither side fits it, it takes the larger one and scrolls.
  const low = await open({ height: 200 })
  await low.page.evaluate(() => { const list = document.querySelector('.project-workspace__results'); list.scrollTop = list.scrollHeight })
  await low.menuOf('Paper').click()
  assert.ok(await low.page.evaluate(() => {
    const area = document.querySelector('.project-workspace__results').getBoundingClientRect()
    const menu = document.querySelector('.m-menu')
    const box = menu.getBoundingClientRect()
    return box.top >= area.top && box.bottom <= area.bottom && menu.scrollHeight > menu.clientHeight
  }))
})

test('the menu works from the keyboard and gives focus back unless an action leaves the list', { skip }, async () => {
  const { page, menuOf, focused } = await open()
  await menuOf('Paper').press('Enter')
  assert.equal(await focused(), 'Edit source')
  await page.keyboard.press('ArrowDown')
  assert.equal(await focused(), 'Build')
  await page.keyboard.press('End')
  assert.equal(await focused(), 'Delete')
  await page.keyboard.press('Escape')
  assert.equal(await focused(), 'Actions for Paper')
  assert.equal(await page.getByRole('menu').count(), 0)

  await page.keyboard.press('Enter')
  await page.getByRole('menuitem', { name: 'Build log' }).press('Enter')
  await page.getByText('No such command').waitFor()
  assert.equal(await focused(), 'Actions for Paper')

  await page.keyboard.press('Enter')
  await page.getByRole('menuitem', { name: 'Delete' }).press('Enter')
  const question = page.getByRole('alertdialog')
  await question.waitFor()
  assert.ok(await question.evaluate(node => node.contains(document.activeElement)))
  await question.getByRole('button', { name: 'Cancel' }).press('Enter')
  assert.equal(await focused(), 'Actions for Paper')
})

test('a build started elsewhere leaves the keyboard in the open menu', { skip }, async () => {
  const { page, menuOf, focused } = await open()
  await menuOf('Paper').press('Enter')
  await page.keyboard.press('ArrowDown')
  assert.equal(await focused(), 'Build')
  await page.evaluate(() => window.buildElsewhere())
  assert.ok(await page.getByRole('menuitem', { name: 'Building…' }).isDisabled())
  assert.equal(await focused(), 'Edit source')
  await page.keyboard.press('Escape')
  assert.equal(await focused(), 'Actions for Paper')
})

test('scrolling the list closes the menu; scrolling inside the menu does not', { skip }, async () => {
  const { page, menuOf, focused } = await open({ height: 200 })
  const list = page.locator('.project-workspace__results')
  await list.evaluate(node => { node.scrollTop = node.scrollHeight })
  await menuOf('Paper').click()
  await page.getByRole('menu').evaluate(node => new Promise(done => { node.addEventListener('scroll', () => requestAnimationFrame(done), { once: true }); node.scrollTop = 20 }))
  assert.equal(await page.getByRole('menu').count(), 1)
  await list.evaluate(node => { node.scrollTop -= 40 })
  await page.getByRole('menu').waitFor({ state: 'detached' })
  assert.equal(await focused(), 'Actions for Paper')
})

test('results that share a name say which source each is, up to the Delete question', { skip }, async () => {
  const { page, menuOf } = await open({ height: 600 })
  assert.deepEqual(await page.locator('.project-artifacts__qualifier').allTextContents(), ['draft/main.tex', 'final/main.tex'])
  await page.getByRole('button', { name: 'Open main (final/main.tex)' }).click()
  assert.deepEqual(await page.evaluate(() => window.opened), ['final-main'])
  await menuOf('main (final/main.tex)').click()
  assert.equal(await page.getByRole('menuitem').first().textContent(), ' Edit source')
  await page.getByRole('menuitem', { name: 'Edit source (final/main.tex)' }).waitFor()
  await page.getByRole('menuitem', { name: 'Delete (final/main.tex)' }).click()
  await page.getByRole('alertdialog', { name: 'Delete the artifact “main” (final/main.tex)?' }).waitFor()
})

test('rows are one column in a pane wide enough for two', { skip }, async () => {
  const { page } = await open({ width: 500, height: 600 })
  const lefts = await page.locator('.project-artifacts__card').evaluateAll(cards => cards.map(card => card.getBoundingClientRect().left))
  assert.equal(new Set(lefts).size, 1)
})
