// Leaving a project from its Settings, in Chromium. The question draws over the
// Settings window that asked it and can be answered every time, also once an
// earlier question was cancelled and the window reopened: the window blocks
// the page behind it, never the place its own questions appear in.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../ChatView/__tests__/mountedShellHarness.js'

const shell = await mountedShell(() => '../../ui/__tests__/settingsLeaveQuestion.fixture.jsx', 'the Settings leave question test')
const { skip } = shell

for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  test(`Leave asks an answerable question again after Cancel and reopening Settings (${viewport.width}px)`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, reducedMotion: 'reduce' })
    const page = await context.newPage()
    try {
      await page.goto(`${shell.origin}/shell/`)
      await page.getByRole('button', { name: 'Open settings' }).waitFor()
      page.setDefaultTimeout(5000) // the first load compiles the page; what follows is quick
      const question = page.getByRole('alertdialog')
      const ask = async () => {
        await page.getByRole('button', { name: 'Open settings' }).click()
        await page.getByRole('button', { name: 'Leave', exact: true }).click()
        await question.waitFor()
      }
      await ask()
      await question.getByRole('button', { name: 'Cancel' }).click()
      await question.waitFor({ state: 'detached' })
      await page.keyboard.press('Escape')
      await page.locator('.project-settings__overlay').waitFor({ state: 'detached' })

      await ask()
      // It takes the keyboard, not only the pointer.
      await page.waitForFunction(() => document.querySelector('[role=alertdialog]')?.contains(document.activeElement))
      await question.getByRole('button', { name: 'Leave project' }).click()
      await question.waitFor({ state: 'detached' })
      assert.deepEqual(await page.evaluate(() => window.answers), [false, true])
    } finally {
      await context.close()
    }
  })
}
