// Möbius's own project types can be downloaded from the New project window, in
// Chromium (projectTypeDownloads.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectTypeDownloads.fixture.jsx')

async function open(query) {
  const page = await openPage(query, { viewport: { width: 390, height: 800 } })
  await page.getByRole('button', { name: 'Create project' }).click()
  await page.getByRole('dialog', { name: 'New project' }).waitFor()
  return page
}
const button = (page, name) => page.getByRole('dialog').getByRole('button', { name, exact: true })
const LATEX_MISSING = 'LaTeX document · LaTeX · needs a download'
const typeNames = page => page.getByRole('radio').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label')))

test('a missing type is installed, allowed and used without leaving the window', { skip }, async () => {
  const page = await open()
  await page.getByRole('radio', { name: LATEX_MISSING }).click()
  assert.deepEqual(await typeNames(page), ['Blank project', 'App project', LATEX_MISSING, 'Website · Web Studio · needs a download'])
  await page.getByLabel('Name').fill('Thesis')
  await button(page, 'Get LaTeX').click()
  await page.getByRole('dialog', { name: 'LaTeX requests access' }).waitFor()
  await page.getByText('Run builder scripts').waitFor()
  await button(page, 'Allow access').click()
  await page.getByText('Ready to use · Compile a PDF.').waitFor()
  assert.deepEqual(await typeNames(page), ['Blank project', 'App project', 'LaTeX document · LaTeX', 'Website · Web Studio · needs a download'])
  assert.equal(await page.getByRole('radio', { name: 'LaTeX document · LaTeX' }).getAttribute('aria-checked'), 'true')
  assert.equal(await page.getByLabel('Name').inputValue(), 'Thesis')
  await button(page, 'Create project').click()
  await page.getByRole('dialog').waitFor({ state: 'detached' })
  assert.deepEqual(await page.evaluate(() => [window.server.installs, window.server.created]), [['latex'], [['latex:document', 'Thesis']]])
})

test('Not now keeps the type listed, with nothing created or allowed', { skip }, async () => {
  const page = await open({ installed: 'latex' })
  await page.getByRole('radio', { name: 'LaTeX document · LaTeX' }).click()
  await page.getByText('LaTeX is installed. Allow its access to start projects with it.').waitFor()
  await button(page, 'Review access').click()
  await button(page, 'Not now').click()
  await button(page, 'Review access').waitFor()
  await page.getByLabel('Name').press('Enter')
  await page.getByRole('dialog', { name: 'LaTeX requests access' }).waitFor()
  assert.deepEqual(await page.evaluate(() => [[...window.server.allowed], window.server.installs, window.server.created]), [[], [], []])
})

test('a failed install says why in the window and can be tried again', { skip }, async () => {
  const page = await open()
  await page.evaluate(() => { window.server.failInstall = 'offline' })
  await page.getByRole('radio', { name: LATEX_MISSING }).click()
  await button(page, 'Get LaTeX').click()
  await page.getByText('LaTeX could not be installed. Check your connection and try again.').waitFor()
  await page.getByRole('radio', { name: 'Blank project' }).click()
  assert.equal(await page.getByRole('alert').count(), 0)
  await page.getByRole('radio', { name: LATEX_MISSING }).click()
  await page.evaluate(() => { window.server.failInstall = null })
  await button(page, 'Try again').click()
  await page.getByRole('dialog', { name: 'LaTeX requests access' }).waitFor()
})

test('an installed app whose access cannot be read stays chosen and can be tried again', { skip }, async () => {
  const page = await open()
  await page.evaluate(() => { window.server.failConsent = true })
  await page.getByRole('radio', { name: LATEX_MISSING }).click()
  await button(page, 'Get LaTeX').click()
  await page.getByText('LaTeX is installed, but its access could not be checked. Try again.').waitFor()
  await page.evaluate(() => { window.server.failConsent = false })
  await button(page, 'Try again').click()
  await page.getByRole('dialog', { name: 'LaTeX requests access' }).waitFor()
  assert.deepEqual(await page.evaluate(() => window.server.installs), ['latex'])
})

test('an allowed app whose types cannot be read stays chosen, never swapped for Blank', { skip }, async () => {
  const page = await open({ installed: 'latex' })
  await page.getByRole('radio', { name: 'LaTeX document · LaTeX' }).click()
  await page.getByLabel('Name').fill('Thesis')
  await button(page, 'Review access').click()
  await page.evaluate(() => { window.server.failTemplates = true })
  await button(page, 'Allow access').click()
  await page.getByText('LaTeX is allowed, but its project types could not be loaded. Try again.').waitFor()
  assert.equal(await page.getByRole('radio', { name: /^LaTeX document/ }).getAttribute('aria-checked'), 'true')
  await page.getByLabel('Name').press('Enter')
  await button(page, 'Try again').waitFor()
  await page.evaluate(() => { window.server.failTemplates = false })
  await button(page, 'Try again').click()
  await page.getByText('Ready to use · Compile a PDF.').waitFor()
  await button(page, 'Create project').click()
  await page.getByRole('dialog').waitFor({ state: 'detached' })
  assert.deepEqual(await page.evaluate(() => [window.server.installs, window.server.created]), [[], [['latex:document', 'Thesis']]])
})

test('an install whose answer was lost shows no error once the app is there', { skip }, async () => {
  const page = await open()
  await page.evaluate(() => { window.server.loseInstallAnswer = true })
  await page.getByRole('radio', { name: LATEX_MISSING }).click()
  await button(page, 'Get LaTeX').click()
  await page.getByText('LaTeX could not be installed. Check your connection and try again.').waitFor()
  await page.evaluate(() => window.refreshApps())
  await button(page, 'Not now').click()
  await page.getByText('LaTeX is installed. Allow its access to start projects with it.').waitFor()
  assert.equal(await page.getByRole('alert').count(), 0)
})

test('an install under way never blocks the window or another type', { skip }, async () => {
  const page = await open()
  await page.evaluate(() => { window.server.holdInstall = new Promise(done => { window.finishInstall = done }) })
  await page.getByRole('radio', { name: LATEX_MISSING }).click()
  await button(page, 'Get LaTeX').click()
  assert.ok(await button(page, 'Installing…').isDisabled())
  await page.getByRole('radio', { name: 'Blank project' }).click()
  assert.ok(await button(page, 'Create project').isEnabled())
  await button(page, 'Close').click()
  await page.getByRole('button', { name: 'Create project' }).click()
  await page.evaluate(() => window.finishInstall())
  // Installed while another type is chosen: it waits to be asked about.
  await page.getByRole('radio', { name: 'LaTeX document · LaTeX', exact: true }).click()
  await button(page, 'Review access').waitFor()
})

for (const [leaving, leave, closes] of [
  ['a press outside', page => page.mouse.click(5, 5), true],
  ['one Escape', page => page.keyboard.press('Escape'), true],
  ['Not now', page => button(page, 'Not now').click(), false],
]) {
  test(`an install that finishes behind the open Import menu takes the menu with it: ${leaving}`, { skip }, async () => {
    const page = await open()
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.evaluate(() => { window.server.holdInstall = new Promise(done => { window.finishInstall = done }) })
    await page.getByRole('radio', { name: LATEX_MISSING }).click()
    await button(page, 'Get LaTeX').click()
    await button(page, 'Import').click()
    await page.getByRole('menu').waitFor()
    await page.evaluate(() => window.finishInstall())
    await page.getByRole('dialog', { name: 'LaTeX requests access' }).waitFor()
    await leave(page)
    await page.getByRole('dialog', { name: 'LaTeX requests access' }).waitFor({ state: 'detached', timeout: 5000 })
    assert.equal(await page.getByRole('dialog').count(), closes ? 0 : 1)
    assert.equal(await page.getByRole('menu').count(), 0)
    assert.deepEqual(errors, [])
  })
}

test('an allowed app offers only its own type, never a second copy', { skip }, async () => {
  const page = await open({ installed: 'latex,webstudio', allowed: 'latex,webstudio' })
  assert.deepEqual(await typeNames(page), ['Blank project', 'App project', 'LaTeX document · LaTeX', 'Website · Web Studio'])
})
