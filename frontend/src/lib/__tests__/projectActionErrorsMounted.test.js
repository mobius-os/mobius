// What a Projects button says when it fails, in Chromium
// (projectActionErrors.fixture.jsx): words for the person reading, never the
// browser's "Failed to fetch" or a bare status code.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectActionErrors.fixture.jsx')
const UNREACHED = 'Couldn’t reach Möbius. Check your connection and try again.'
const press = (page, name) => page.getByRole('button', { name, exact: true }).click()

const ACTIONS = {
  'fetching from GitHub': {
    show: 'git', ready: page => page.getByText('Direct branch sync').click(), act: page => press(page, 'Fetch'), otherwise: 'Could not fetch this project.',
  },
  'creating a copy link': {
    show: 'copy', act: page => press(page, 'Create copy link'), otherwise: 'Could not create the link.',
  },
  'saving a copy': {
    show: 'save', act: page => press(page, 'Save my copy'), otherwise: 'Could not save your copy.', then: ' Saving again continues with this same copy, so you won’t get two.',
  },
  'creating a project': {
    show: 'new', ready: page => press(page, 'Create project'), act: page => press(page.getByRole('dialog'), 'Create project'), otherwise: 'Could not create that project.',
  },
}

for (const [name, { show, ready, act, otherwise, then = '' }] of Object.entries(ACTIONS)) {
  test(`${name} fails in plain words`, { skip }, async () => {
    const page = await open({ show })
    page.setDefaultTimeout(5000)
    await ready?.(page)
    for (const [broken, said] of [['offline', UNREACHED], [502, UNREACHED], [500, otherwise]]) {
      await page.evaluate(value => { window.broken = value }, broken)
      await act(page)
      await page.getByRole('alert').getByText(said + then, { exact: true }).waitFor()
    }
  })
}

test('existing work: a failed list says why, and an empty one claims nothing untrue', { skip }, async () => {
  const page = await open({ show: 'new' })
  page.setDefaultTimeout(5000)
  await press(page, 'Create project')
  await press(page, 'Import')
  await page.evaluate(() => { window.broken = 502 })
  await page.getByRole('menuitem', { name: 'Existing work' }).click()
  await page.getByRole('alert').getByText(UNREACHED, { exact: true }).waitFor()
  await page.evaluate(() => { window.broken = null })
  await press(page, 'Try again')
  await page.getByText('Nothing to add. Work already in Projects and apps installed from the Store aren’t listed here.').waitFor()
})

test('only a copy link the server could not read is blamed on the link', { skip }, async () => {
  for (const [broken, said] of [
    ['422', 'This copy link didn’t work. Ask the sender to copy the full link again.'],
    ['500', 'Couldn’t check this copy link.'],
    ['offline', UNREACHED],
  ]) {
    for (const show of ['link', 'save']) {
      const page = await open({ show, broken })
      page.setDefaultTimeout(5000)
      assert.equal(await page.getByRole('alert').locator('p').innerText(), said, `${show} ${broken}`)
    }
  }
})
