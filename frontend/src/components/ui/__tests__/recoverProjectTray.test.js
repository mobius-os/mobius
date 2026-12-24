// Recovering a project from the notification tray, in Chromium: the question
// it may ask opens over the tray and answers on its own. Whatever the answer,
// the tray stays open under it, so backing out leads back to Undo and a
// refused request says so there.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../ChatView/__tests__/mountedShellHarness.js'

const shell = await mountedShell(() => '../../ui/__tests__/recoverProjectTray.fixture.jsx', 'the project recovery question test')
const { skip } = shell

async function askedFromTray(run) {
  const context = await shell.browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce' })
  const page = await context.newPage()
  try {
    await page.goto(`${shell.origin}/shell/`)
    await page.getByRole('button', { name: /^Notifications/ }).click()
    page.setDefaultTimeout(5000) // the first load compiles the page; what follows is quick
    await page.getByRole('button', { name: 'Undo' }).focus()
    // The second press comes while the first is being answered: the server
    // holds its answer until both are in. (A press after the question shows
    // lands on its Cancel, which is focused first.)
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => window.recoveries.length === 1)
    await page.keyboard.press('Enter')
    await page.evaluate(() => window.answerQuestion())
    await page.getByRole('alertdialog').waitFor()
    // It listens for keys from the moment it takes the focus, just after it shows.
    await page.waitForFunction(() => document.activeElement.closest('[role="alertdialog"]'))
    await run(page)
  } finally {
    await context.close()
  }
}

const backOut = {
  Cancel: page => page.getByRole('button', { name: 'Cancel' }).click(),
  Escape: page => page.keyboard.press('Escape'),
  'a press outside': page => page.mouse.click(20, 700),
}
for (const [how, leave] of Object.entries(backOut)) {
  test(`${how} recovers nothing and leaves the tray open with its Undo`, { skip }, () => askedFromTray(async page => {
    await leave(page)
    await page.getByRole('alertdialog').waitFor({ state: 'detached' })
    await page.getByRole('button', { name: 'Undo' }).waitFor()
    // A press outside puts the focus where it was pressed.
    if (how !== 'a press outside') assert.equal(await page.evaluate(() => document.activeElement.textContent), 'Undo', 'the keyboard is back on Undo')
    assert.deepEqual(await page.evaluate(() => window.recoveries), [null])
    // With no question over it, the tray closes on Escape as before.
    await page.keyboard.press('Escape')
    await page.locator('#notification-preview').waitFor({ state: 'detached' })
  }))
}

test('a refused choice says so in the tray it was made from', { skip }, () => askedFromTray(async page => {
  await page.evaluate(() => { window.failNext = true })
  await page.getByRole('button', { name: 'Bring them back' }).click()
  await page.getByText('Project files are unavailable.').waitFor()
  assert.deepEqual(await page.evaluate(() => window.recoveries), [null, 'keep'])
}))

test('a choice recovers the project and the tray says it was restored', { skip }, () => askedFromTray(async page => {
  await page.getByRole('button', { name: 'Recover without them' }).click()
  await page.getByText('Restored').waitFor()
  assert.deepEqual(await page.evaluate(() => window.recoveries), [null, 'end'])
}))
