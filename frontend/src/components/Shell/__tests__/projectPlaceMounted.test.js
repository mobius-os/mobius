// A project is a Möbius of its own: the real App in Chromium, over a fake
// backend with two projects (chatOpen.fixture.jsx, `?in-projects`).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import * as paneModel from '../paneModel.js'
import { mountedShell } from '../../ChatView/__tests__/mountedShellHarness.js'

const shell = await mountedShell(() => '../../Shell/__tests__/chatOpen.fixture.jsx', 'the mounted project test')
const { skip } = shell

const chat = id => ({ kind: 'chat', id })
const project = id => ({ kind: 'project', id })
// Two projects side by side in Builder, one of them with a chat of its own as
// a tab: a layout an earlier version could save.
const SIDE_BY_SIDE = {
  v: 1, viewMode: 'panes',
  layout: { id: 's0', dir: 'row', a: 'pA', b: 'pB', ratio: 0.5 },
  panes: {
    pA: { id: 'pA', tabs: [chat('target'), project('garden')], activeTabKey: 'project:garden' },
    pB: { id: 'pB', tabs: [project('kitchen'), chat('kitchen-b')], activeTabKey: 'chat:kitchen-b' },
  },
  focusedPaneId: 'pA', nextId: 2,
}

async function open(t, query = '', saved = null) {
  const context = await shell.browser.newContext({ viewport: { width: 1400, height: 900 } })
  t.after(() => context.close())
  if (saved) {
    await context.addInitScript(([key, value]) => localStorage.setItem(key, value),
      [paneModel.STORAGE_KEY, JSON.stringify(saved)])
  }
  const page = await context.newPage()
  await page.goto(`${shell.origin}/shell/?in-projects${query}`)
  return page
}
const openProject = page => page.locator('.project-nav__header:visible')
const chatOnScreen = (page, id) => page.locator(`[data-chat-surface="painted"][data-chat-id="${id}"]`).waitFor({ timeout: 60000 })
const sidebarChats = page => page.locator('.drawer [data-drawer-key^="chat:"]')
  .evaluateAll(rows => rows.map(row => row.dataset.drawerKey.slice(5)))

async function search(page, text, title) {
  await page.keyboard.press('Control+k')
  await page.getByRole('combobox').fill(text)
  await page.getByRole('option', { name: title }).click()
}

test('two projects saved side by side come back as the one in front, and leaving it shows no project chat', { skip }, async t => {
  const page = await open(t, '', SIDE_BY_SIDE)
  await openProject(page).waitFor({ timeout: 60000 })
  assert.deepEqual(await openProject(page).allTextContents(), ['garden'])
  assert.equal(await page.locator('.workspace__chrome:visible, .shell__tabstrip--single-builder:visible').count(), 0)

  await page.getByRole('button', { name: 'Back to Projects' }).click()
  await page.locator('.projects-directory').waitFor()
  assert.equal(await page.locator('.shell__tabstrip--single-builder').textContent(), 'Chat targetProjects')
  assert.deepEqual(await sidebarChats(page), ['target', 'previous', 'other'], 'pinned project chats included')
})

test('a link to a project’s chat opens it in its project, over whichever project was open', { skip }, async t => {
  const page = await open(t, '&chat=garden-b', {
    ...SIDE_BY_SIDE, panes: { ...SIDE_BY_SIDE.panes, pA: { ...SIDE_BY_SIDE.panes.pA, activeTabKey: 'chat:target' } }, project: 'kitchen',
  })
  await openProject(page).filter({ hasText: 'garden' }).waitFor({ timeout: 60000 })
  await chatOnScreen(page, 'garden-b')
  assert.equal(await openProject(page).count(), 1)
})

test('search opens a project’s chat in its project, and Back retraces the way through each', { skip }, async t => {
  const page = await open(t, '&chat=target')
  await page.locator('.drawer [data-drawer-key="chat:target"]').waitFor({ timeout: 60000 })
  await search(page, 'kitchen', /Chat kitchen-b/)
  await chatOnScreen(page, 'kitchen-b')
  await search(page, 'garden', /Chat garden-a/)
  await chatOnScreen(page, 'garden-a')
  assert.deepEqual(await openProject(page).allTextContents(), ['garden'], 'one project at a time')
  await page.goBack()
  await chatOnScreen(page, 'kitchen-b')
  await page.goBack()
  await page.locator('.drawer [data-drawer-key="chat:target"]').waitFor()
  assert.equal(await openProject(page).count(), 0)
})

test('a chat open here that joins a project moves into it: the one on screen with the owner, another out of sight', { skip }, async t => {
  const page = await open(t, '&chat=target', {
    ...SIDE_BY_SIDE,
    panes: {
      pA: { id: 'pA', tabs: [chat('target')], activeTabKey: 'chat:target' },
      pB: { id: 'pB', tabs: [chat('previous'), chat('other')], activeTabKey: 'chat:other' },
    },
  })
  await page.locator('.drawer [data-drawer-key="chat:previous"]').waitFor({ timeout: 60000 })
  await page.evaluate(() => window.chatOpen.joinProject('previous', 'kitchen'))
  await page.locator('.drawer [data-drawer-key="chat:previous"]').waitFor({ state: 'detached' })
  assert.equal(await openProject(page).count(), 0, 'the owner stays where they are')

  await page.evaluate(() => window.chatOpen.joinProject('target', 'garden'))
  await openProject(page).filter({ hasText: 'garden' }).waitFor()
  await chatOnScreen(page, 'target')
  const { panes } = await page.evaluate(key => JSON.parse(localStorage.getItem(key)), paneModel.STORAGE_KEY)
  assert.deepEqual(Object.values(panes).flatMap(pane => pane.tabs), [chat('other')], 'and neither stays a tab here')
})
