// The one bar over a file or artifact, drawn by Chromium in narrow panes
// (projectToolbar.fixture.jsx): everything the bar offers stays inside it and
// is what a press there reaches, with the rest in its ••• menu, which the
// keyboard can use; and full screen keeps a PDF's page buttons.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectToolbar.fixture.jsx')

async function open({ show, width, name = false, status = '', project = '' }) {
  // A touch pointer has the larger buttons, so it is the tighter case.
  const page = await openPage({ show, width, name: name ? 1 : 0, status, project }, { viewport: { width: Math.max(width, 1000), height: 700 }, hasTouch: true, isMobile: true })
  await page.waitForSelector('.project-toolbar')
  return { page, button: label => page.locator('.project-toolbar').getByRole('button', { name: label, exact: true }) }
}

// Each visible button of the bar that is cut off by its pane, or lies under
// something else at its middle or just inside either end.
function unreachable(page) {
  return page.evaluate(() => {
    const bar = document.querySelector('.project-toolbar').getBoundingClientRect()
    return [...document.querySelectorAll('.project-toolbar__row button, .project-toolbar__row a')].filter(node => node.offsetParent && !node.closest('.m-menu')).flatMap(node => {
      const box = node.getBoundingClientRect()
      const y = (box.top + box.bottom) / 2
      const reached = box.left >= bar.left && box.right <= bar.right
        && [box.left + 3, (box.left + box.right) / 2, box.right - 3].every(x => node.contains(document.elementFromPoint(x, y)))
      return reached ? [] : [node.getAttribute('aria-label') || node.textContent]
    })
  })
}
const menuLabels = page => page.locator('.project-toolbar__menu [role^="menuitem"]').allTextContents().then(labels => labels.map(label => label.trim()))

for (const width of [360, 390, 560, 720]) {
  for (const name of [false, true]) {
    const where = `${width}px${name ? ', with its name in the bar' : ''}`
    test(`a website keeps its two widths, Reload and its actions at ${where}`, { skip }, async () => {
      const { page, button } = await open({ show: 'website', width, name })
      await button('Reload').waitFor()
      assert.deepEqual(await unreachable(page), [])
      await button('Phone').click()
      assert.equal(await button('Phone').getAttribute('aria-pressed'), 'true')
      await button('Desktop').click()
      assert.equal(await button('Desktop').getAttribute('aria-pressed'), 'true')
      await page.context().close()
    })

    for (const status of ['stale', 'error']) test(`a PDF (${status}) keeps its pages, Download and Rebuild at ${where}`, { skip }, async () => {
      const { page, button } = await open({ show: 'pdf', width, name, status })
      await page.waitForSelector('[aria-label="Page 1 of 2"]')
      assert.deepEqual(await unreachable(page), [])
      const wide = await button('Download').isVisible()
      if (!wide) await button('More actions').click()
      const offered = wide ? ['Download', 'Rebuild'] : await menuLabels(page)
      for (const label of ['Download', 'Rebuild']) assert.ok(offered.includes(label), `${label} in ${offered}`)
      if (wide) for (const label of offered) assert.ok(await button(label).isVisible(), label)
      await page.context().close()
    })

    test(`a changed file being edited, with a failed save, keeps Done at ${where}`, { skip }, async () => {
      const { page, button } = await open({ show: 'editor', width, name })
      // A file asked for by name, as the fixture's own page does, opens to edit.
      if (!name) await button('Edit').click()
      const box = page.locator('.cm-content')
      await box.click()
      await page.keyboard.type('More ')
      await page.getByText('Not saved', { exact: true }).waitFor({ timeout: 15000 })
      await button('Changes').click()
      assert.deepEqual(await unreachable(page), [])
      assert.ok(await button('Done').isVisible())
      if (await button('More actions').isVisible()) {
        await button('More actions').click()
        assert.deepEqual(await menuLabels(page), ['Side by side', 'Inline'])
      }
      await page.context().close()
    })
  }
}

for (const width of [360, 390]) for (const show of ['unbuilt', 'website']) for (const project of ['Research notes', 'Community garden plan for the whole of next year']) {
  test(`the link back to “${project}” gives way before the name of what is open (${show}) at ${width}px`, { skip }, async () => {
    const { page, button } = await open({ show, width, name: true, project })
    const title = page.locator('.project-toolbar__title', { hasText: 'Garden site' })
    await title.waitFor({ state: 'attached' })
    // Measured by its text: scrollWidth rounds, and a fraction short already draws “…”.
    assert.ok(await title.evaluate(node => {
      const text = document.createRange()
      text.selectNodeContents(node)
      return text.getBoundingClientRect().width <= node.getBoundingClientRect().width
    }), 'the whole name shows')
    assert.deepEqual(await unreachable(page), [])
    assert.ok(await button(`Back to ${project}`).isVisible())
    await page.context().close()
  })
}

test('the ••• menu takes the keyboard: first row, arrows, and Escape back to its button', { skip }, async () => {
  const { page, button } = await open({ show: 'pdf', width: 390 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  const focused = () => page.evaluate(() => document.activeElement.getAttribute('aria-label') || document.activeElement.textContent.trim())
  await button('More actions').focus()
  await page.keyboard.press('Enter')
  assert.equal(await focused(), 'Zoom in')
  await page.keyboard.press('ArrowDown')
  assert.equal(await focused(), 'Zoom out')
  await page.keyboard.press('End')
  assert.equal(await focused(), 'Full screen')
  await page.keyboard.press('Home')
  await page.keyboard.press('Enter')
  assert.equal(await focused(), 'Zoom in', 'zooming again needs no reopening')
  await page.keyboard.press('Escape')
  assert.equal(await focused(), 'More actions')
  assert.equal(await page.locator('[role="menu"]').count(), 0)
  await page.context().close()
})

test('the menu keeps the keyboard when zooming reaches its limit, either way', { skip }, async () => {
  const { page, button } = await open({ show: 'pdf', width: 390 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  const focused = () => page.evaluate(() => document.activeElement.textContent.trim())
  await button('More actions').press('Enter')
  const reach = async (row, next) => {
    for (let i = 0; i < 20 && await focused() === row; i++) await page.keyboard.press('Enter')
    assert.equal(await focused(), next)
    assert.ok(await page.getByRole('menuitem', { name: row }).isDisabled())
  }
  await reach('Zoom in', 'Zoom out')
  await reach('Zoom out', 'Zoom in')
  await page.keyboard.press('ArrowDown')
  assert.equal(await focused(), 'Fit page')
  await page.context().close()
})

test('a PDF’s controls go with it when its rebuilt output cannot be read, and come back with it', { skip }, async () => {
  const { page, button } = await open({ show: 'pdf', width: 900 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  await page.evaluate(() => { window.lostOutput = true })
  await button('Rebuild').click()
  await page.getByText('Couldn’t load the document').waitFor()
  for (const label of ['Next PDF page', 'Zoom in', 'Fit page', 'Download']) assert.equal(await button(label).count(), 0, label)
  await page.evaluate(() => { window.lostOutput = false })
  await button('Rebuild').click()
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  assert.ok(await button('Download').isEnabled())
  await page.context().close()
})

test('a project’s PDF file has its page buttons in Preview, not over its Changes', { skip }, async () => {
  const { page, button } = await open({ show: 'file', width: 390 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  await button('Next PDF page').click()
  await page.waitForSelector('[aria-label="Page 2 of 2"]')
  await button('Changes').click()
  await button('Next PDF page').waitFor({ state: 'detached' })
  await button('Preview').click()
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  await page.context().close()
})

test('a PDF’s pages turn in full screen, under the same one bar', { skip }, async () => {
  const { page } = await open({ show: 'pdf', width: 900 })
  await page.waitForSelector('[aria-label="Page 1 of 2"]')
  await page.locator('.project-toolbar').getByRole('button', { name: 'Full screen' }).click()
  await page.waitForFunction(() => document.fullscreenElement)
  const inside = page.locator(':fullscreen')
  await inside.getByRole('button', { name: 'Next PDF page' }).click()
  await inside.locator('[aria-label="Page 2 of 2"]').waitFor()
  assert.equal(await page.locator('.project-toolbar').count(), 1)
  await inside.getByRole('button', { name: 'Exit full screen' }).click()
  await page.waitForFunction(() => !document.fullscreenElement)
  await page.context().close()
})
