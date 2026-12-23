// Pinning and unpinning a project's chat from the keyboard, in Chromium
// (projectPinnedChats.fixture.jsx): the row moves to another list, and focus
// goes with it.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectPinnedChats.fixture.jsx')

async function open(query) {
  const page = await openPage(query, { viewport: { width: 1000, height: 700 } })
  const row = title => page.locator('.project-chat-row', { hasText: title })
  await page.locator('.project-chat-row').first().waitFor()
  return {
    page,
    row,
    // The row's menu, opened and answered from the keyboard.
    choose: async (title, action) => {
      await row(title).focus()
      await page.keyboard.press('Shift+F10')
      const item = page.getByRole('menuitem', { name: action, exact: true })
      await page.waitForFunction(() => document.activeElement.getAttribute('role') === 'menuitem')
      await item.press('Enter')
      await page.getByRole('menu').waitFor({ state: 'detached' })
    },
    // What has focus, once it has settled on something.
    focused: async () => {
      await page.waitForFunction(() => document.activeElement !== document.body, null, { timeout: 3000 }).catch(() => {})
      return page.evaluate(() => [
        document.activeElement.closest('section')?.getAttribute('aria-label') || document.activeElement.closest('section')?.querySelector('h2')?.textContent || '',
        document.activeElement.textContent,
      ])
    },
  }
}

test('focus follows a chat into Pinned and back, also when it was the last one there', { skip }, async () => {
  const { page, choose, focused } = await open()
  assert.equal(await page.getByRole('heading', { name: 'Pinned' }).count(), 0, 'no empty Pinned section')
  await choose('Plan', 'Pin')
  assert.deepEqual(await focused(), ['Pinned1', 'Plan'])
  await choose('Plan', 'Unpin')
  assert.deepEqual(await focused(), ['Chats', 'Plan'])
})

test('a chat unpinned into a collapsed group leaves focus on that group\'s heading', { skip }, async () => {
  const { choose, focused } = await open({ pinned: 'outline', collapsed: 'today,earlier' })
  await choose('Outline', 'Unpin')
  assert.deepEqual(await focused(), ['Chats', 'Earlier'])
})

test('a row that moves only after its menu closed takes focus along, unless focus has left it', { skip }, async () => {
  const first = await open({ late: 1 })
  await first.choose('Outline', 'Pin')
  assert.deepEqual(await first.focused(), ['Chats', 'Outline'])
  await first.page.evaluate(() => window.arrive())
  assert.deepEqual(await first.focused(), ['Pinned1', 'Outline'])

  const second = await open({ late: 1 })
  await second.choose('Outline', 'Pin')
  // The closing menu hands focus back a frame later; only then does it leave.
  assert.deepEqual(await second.focused(), ['Chats', 'Outline'])
  await second.row('Sources').focus()
  await second.page.evaluate(() => window.arrive())
  assert.deepEqual(await second.focused(), ['Chats', 'Sources'])
})
