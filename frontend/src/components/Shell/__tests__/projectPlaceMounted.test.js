// A project is a Möbius of its own: the real App in Chromium, over a fake
// backend with two projects (chatOpen.fixture.jsx, `?in-projects`).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import * as paneModel from '../paneModel.js'
import * as tabModel from '../tabModel.js'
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
    await context.addInitScript(([key, value]) => { if (!localStorage.getItem(key)) localStorage.setItem(key, value) },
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

test('a notice about a shared chat steps out of a project to the Shared list', { skip }, async t => {
  const page = await open(t, '&chat=garden-a')
  await chatOnScreen(page, 'garden-a')
  await page.evaluate(() => navigator.serviceWorker.dispatchEvent(new MessageEvent('message', {
    data: { type: 'notification-click', target: '/shell/?drawer=shared' },
  })))
  await page.locator('.drawer [data-list-tab="shared"][aria-selected="true"]').waitFor()
  await page.locator('.projects-directory').waitFor()
  assert.equal(await openProject(page).count(), 0)
})

for (const opened of [true, false]) {
  test(`a chat on screen that joins a project stays the one shown, also when only the chat list is refreshed (its project ${opened ? 'opened before' : 'never opened'})`, { skip }, async t => {
    const page = await open(t, '&chat=target')
    await page.locator('.drawer [data-drawer-key="chat:target"]').waitFor({ timeout: 60000 })
    if (opened) {
      await search(page, 'garden', /Chat garden-a/)
      await chatOnScreen(page, 'garden-a')
      await page.goBack()
      await chatOnScreen(page, 'target')
    }
    await page.evaluate(() => window.chatOpen.joinProject('target', 'garden', { onlyChats: true }))
    await openProject(page).filter({ hasText: 'garden' }).waitFor()
    await chatOnScreen(page, 'target')
    await page.waitForTimeout(500)
    await chatOnScreen(page, 'target')
  })
}

test('search opens a chat that joined a project after the project was last open', { skip }, async t => {
  const page = await open(t, '&chat=target')
  await page.locator('.drawer [data-drawer-key="chat:target"]').waitFor({ timeout: 60000 })
  await search(page, 'garden', /Chat garden-a/)
  await chatOnScreen(page, 'garden-a')
  await page.goBack()
  await chatOnScreen(page, 'target')
  await page.evaluate(() => window.chatOpen.joinProject('other', 'garden'))
  await page.locator('.drawer [data-drawer-key="chat:other"]').waitFor({ state: 'detached' })
  await search(page, 'other', /Chat other/)
  await chatOnScreen(page, 'other')
  await page.waitForTimeout(500)
  await chatOnScreen(page, 'other')
})

const APP = { kind: 'app', id: '7' }
const LEFT_WITH = {
  'Standard': { viewMode: 'single', tabs: [chat('previous')] },
  'Builder, a chat in front': { viewMode: 'panes', tabs: [chat('previous')] },
  'Builder, an app in front': { viewMode: 'panes', tabs: [chat('previous'), APP] },
  'Builder, Projects in front': { viewMode: 'panes', tabs: [chat('previous'), tabModel.projectsTab()] },
}
for (const [where, { viewMode, tabs }] of Object.entries(LEFT_WITH)) for (const reloaded of [false, true]) {
  test(`Back from a project that Möbius started again in${reloaded ? ', then reloaded,' : ''} reaches the owner’s own screen as it was (${where})`, { skip }, async t => {
    const saved = { pA: { id: 'pA', tabs, activeTabKey: tabModel.tabKey(tabs.at(-1)) } }
    const page = await open(t, '&app-installed&chat=garden-a', { ...SIDE_BY_SIDE, viewMode, layout: 'pA', panes: saved })
    await chatOnScreen(page, 'garden-a')
    const again = await page.context().newPage()
    await again.goto(`${shell.origin}/shell/?in-projects&app-installed`)
    await openProject(again).waitFor({ timeout: 60000 })
    if (reloaded) {
      // The address says what the fake backend has; Möbius shortens it.
      await again.evaluate(() => history.replaceState(history.state, '', '/shell/?in-projects&app-installed'))
      await again.reload()
      await openProject(again).waitFor({ timeout: 60000 })
    }
    await again.goBack()
    await openProject(again).waitFor({ state: 'detached' })
    await again.waitForTimeout(500)
    assert.equal(await openProject(again).count(), 0)
    if (viewMode === 'panes') {
      const left = await again.evaluate(key => JSON.parse(localStorage.getItem(key)), paneModel.STORAGE_KEY)
      const { tabs: still, activeTabKey } = left.panes.pA
      assert.deepEqual([left.viewMode, still, activeTabKey], [viewMode, tabs, saved.pA.activeTabKey])
    }
    if (tabs.length === 1 && viewMode === 'panes') await chatOnScreen(again, 'previous')
  })
}
