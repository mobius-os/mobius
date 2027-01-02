// Shared chats in Chromium over an in-page fake backend
// (sharedChats.fixture.jsx): the sidebar's Chats / Shared / Archived tabs fit
// a phone, the sharing sheet opens from the chat's menu and the sidebar row,
// each person's message names its author for the owner and for a guest, a guest
// is never offered the owner's approvals and keys, an invitation's notice opens
// the Shared list, a join link survives a lost answer, and the public page
// draws the allow-listed chat with its pictures, without a credential, and
// reads it again on `changed`. With SHARED_CHATS_SHOTS=<dir>, each state is also
// saved there as a PNG for review.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'sharedChats.fixture.jsx', 'the mounted shared chats test')
const { skip } = shell
const SHOTS = process.env.SHARED_CHATS_SHOTS || ''

async function open(query, { width = 426, height = 860, touch = width < 1024, prepare = null } = {}) {
  const context = await shell.browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1, isMobile: touch, hasTouch: touch })
  // The frame of a chat opened as a guest is another document: left empty, so
  // `window.frameReady` speaks for it.
  await context.route('**/shell/embed/chat', route => route.fulfill({ contentType: 'text/html', body: '' }))
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', error => {
    // The test server runs with HMR off, so Vite's client never opens its socket.
    if (/WebSocket closed without opened/.test(error.message)) return
    errors.push(error)
    process.stderr.write(`Browser exception: ${error.stack}\n`)
  })
  await prepare?.(page)
  await page.goto(`${shell.origin}/shell/?${query}`)
  return { context, page, errors }
}
// The picture the public page's sample reply shows.
const ROUTE_MAP = `<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360">
  <rect width="640" height="360" fill="#e8e2d4"/><path d="M0 300q160-50 320-10t320-30v100H0z" fill="#9cc4d8"/>
  <path d="M0 90h640M0 190h640M120 0v280M290 0v290M470 0v270" stroke="#fff" stroke-width="14"/>
  <path d="M60 240q90-30 120-90t130-40 110 60 160-90" fill="none" stroke="#2f8f4e" stroke-width="8" stroke-linecap="round"/>
  <circle cx="60" cy="240" r="12" fill="#2f8f4e"/><circle cx="580" cy="80" r="12" fill="#c8452f"/></svg>`
async function shot(page, name) {
  if (!SHOTS) return
  await mkdir(SHOTS, { recursive: true })
  // Let entrance fades finish, so the capture shows the settled screen.
  await page.evaluate(() => Promise.all(document.getAnimations()
    .filter(animation => Number.isFinite(animation.effect?.getComputedTiming?.().endTime))
    .map(animation => animation.finished.catch(() => {}))))
  await page.evaluate(() => document.fonts?.ready)
  await page.screenshot({ path: join(SHOTS, `${name}.png`) })
}
// Vertical centres of `selector`'s matches inside each `rowSelector` row: one
// row's parts must share a centre line (mobius-development, Interface details).
const rowCentres = (page, rowSelector, partSelector) => page.evaluate(([rows, parts]) => (
  [...document.querySelectorAll(rows)].map(row => [...row.querySelectorAll(parts)]
    .filter(node => node.getBoundingClientRect().height)
    .map(node => { const box = node.getBoundingClientRect(); return Math.round((box.top + box.height / 2) * 2) / 2 }))
), [rowSelector, partSelector])
function assertLevel(rows, label) {
  assert.ok(rows.length > 0, `${label}: rows are drawn`)
  for (const centres of rows) {
    assert.ok(Math.max(...centres) - Math.min(...centres) <= 1, `${label}: one centre line, got ${centres.join(', ')}`)
  }
  return rows
}

async function openSidebar(page) {
  await page.locator('.chat__msg--user').first().waitFor({ timeout: 60000 })
  await settled(page)
  // A phone's sidebar is closed until the brand toggles it.
  if (!(await page.getByRole('tab', { name: 'Shared' }).isVisible())) {
    await page.getByRole('button', { name: 'Toggle navigation' }).click()
  }
  await page.getByRole('tab', { name: 'Shared' }).waitFor({ timeout: 60000 })
  await settled(page)
}
const rowTitles = page => page.locator('#drawer-list-panel .drawer__item-text').allInnerTexts()

for (const width of [360, 426, 1280]) {
  test(`Chats, Shared and Archived fit one line and list shared chats apart (${width}px)`, { skip }, async () => {
    const { context, page, errors } = await open('chat=notes', { width })
    try {
      await openSidebar(page)
      const tabs = await page.evaluate(() => {
        const list = document.querySelector('[role="tablist"][aria-label="Chat lists"]').getBoundingClientRect()
        return [...document.querySelectorAll('[role="tab"][data-list-tab]')].map(tab => {
          const box = tab.getBoundingClientRect()
          const name = tab.querySelector('.drawer__tab-name')
          return { text: tab.textContent.trim(), top: Math.round(box.top), right: box.right, listRight: list.right, clipped: name.scrollWidth > name.clientWidth }
        })
      })
      assert.deepEqual(tabs.map(tab => tab.text), ['Chats', 'Shared', 'Archived'])
      for (const tab of tabs) {
        assert.equal(tab.top, tabs[0].top, `${tab.text} sits on the tabs' one line`)
        assert.ok(tab.right <= tab.listRight + 0.5, `${tab.text} fits inside the sidebar (${tab.right} > ${tab.listRight})`)
        assert.equal(tab.clipped, false, `${tab.text} is not cut off`)
      }
      assertLevel(await rowCentres(page, '[role="tablist"][aria-label="Chat lists"]', '.drawer__tab .drawer__section-icon, .drawer__tab-name, .drawer__tab-separator'), 'the tab row')
      if (width === 426) await shot(page, 'tabs-426-chats')
      assert.ok(!(await rowTitles(page)).includes('Weekend in Lisbon'), 'a shared chat is not under Chats')
      await page.getByRole('tab', { name: 'Shared' }).click()
      await settled(page)
      assert.deepEqual(await rowTitles(page), ['Weekend in Lisbon', 'Household budget'],
        'Shared lists live shared chats, newest first; the pinned one stays pinned and the archived one archived')
      // Each shows the people it is shared with; the symbol stands in when only a link is on.
      assert.deepEqual(await page.locator('#drawer-list-panel .drawer__item').evaluateAll(rows => rows.map(row => (
        [...row.querySelectorAll('.person-picture, .drawer__item-shared')].map(mark => mark.getAttribute('aria-label'))
      ))), [['@alice', '@bob'], ['Shared by public link']])
      assertLevel(await rowCentres(page, '#drawer-list-panel .drawer__item', '.drawer__item-icon, .drawer__item-text, .person-picture, .drawer__item-shared svg'), 'a Shared row')
      await shot(page, `tabs-${width}-shared`)
      await page.getByRole('tab', { name: 'Archived' }).click()
      await settled(page)
      assert.deepEqual(await rowTitles(page), ['Old tax questions'])
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  })
}

test('going back and forth between Chats and Shared never moves a scrolled sidebar', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&many=1')
  try {
    await openSidebar(page)
    const tabsTop = () => page.locator('.drawer__tabs').evaluate(node => Math.round(node.getBoundingClientRect().top))
    const extent = () => page.locator('.drawer__scroll--navigation').evaluate(node => node.scrollHeight)
    const start = await tabsTop()
    await page.locator('.drawer__scroll--navigation').evaluate((node, by) => { node.scrollTop = by }, start - 120)
    await settled(page)
    const [top, height] = [await tabsTop(), await extent()]
    assert.ok(top < start, 'the sidebar is scrolled, with its tabs still in view')
    // The second and third rounds start with the floor the first one left.
    for (let round = 1; round <= 3; round += 1) {
      await page.getByRole('tab', { name: 'Shared' }).click()
      await settled(page)
      assert.ok(Math.abs(await tabsTop() - top) <= 1, `round ${round}: opening Shared keeps the place (${await tabsTop()} vs ${top})`)
      await page.getByRole('tab', { name: 'Chats' }).click()
      await settled(page)
      assert.ok(Math.abs(await tabsTop() - top) <= 1, `round ${round}: closing it keeps the place (${await tabsTop()} vs ${top})`)
      assert.ok(Math.abs(await extent() - height) <= 1, `round ${round}: the Chats list keeps its full height`)
    }
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('chats shared with the owner are there when Shared opens, in the rows’ own columns', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&received=1')
  try {
    await openSidebar(page)
    await page.waitForTimeout(3000)
    await settled(page)
    const tops = await page.evaluate(async () => {
      document.querySelector('[data-list-tab="shared"]').click()
      const seen = new Set()
      for (let i = 0; i < 20; i += 1) {
        await new Promise(requestAnimationFrame)
        const last = [...document.querySelectorAll('#drawer-list-panel .drawer__item')].at(-1)
        seen.add(Math.round(last?.getBoundingClientRect().top ?? -1))
      }
      return [...seen]
    })
    assert.equal(tops.length, 1, `the rows never move after the first frame (${tops.join(', ')})`)
    await shot(page, 'tabs-426-received')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

const drawerShown = page => page.evaluate(() => ({
  open: document.getElementById('navigation-drawer')?.getAttribute('aria-hidden') === 'false',
  list: document.querySelector('[data-list-tab][aria-selected="true"]')?.dataset.listTab,
}))

for (const width of [426, 1280]) {
  test(`an invitation’s notice opens the Shared list, in an open window and a new one (${width}px)`, { skip }, async () => {
    const warm = await open('chat=notes&received=1', { width })
    try {
      await warm.page.locator('.chat__msg--user').first().waitFor({ timeout: 60000 })
      await settled(warm.page)
      const tap = () => warm.page.evaluate(() => navigator.serviceWorker.dispatchEvent(new MessageEvent('message', {
        data: { type: 'notification-click', target: '/shell/?drawer=shared' },
      })))
      await tap()
      await warm.page.getByText('Kitchen plans').waitFor()
      assert.deepEqual(await drawerShown(warm.page), { open: true, list: 'shared' })
      // One that arrives while the list is on screen shows at once.
      await warm.page.evaluate(() => window.newInvitation())
      await warm.page.getByText('Band practice').waitFor({ timeout: 5000 })
      // Already open on another list, a second notice shows Shared again.
      await warm.page.getByRole('tab', { name: 'Archived' }).click()
      await tap()
      await warm.page.getByText('Kitchen plans').waitFor()
      assert.deepEqual(await drawerShown(warm.page), { open: true, list: 'shared' })
      assert.deepEqual(warm.errors, [])
    } finally { await warm.context.close() }
    const cold = await open('drawer=shared&received=1', { width })
    try {
      await cold.page.getByText('Kitchen plans').waitFor({ timeout: 60000 })
      await settled(cold.page)
      assert.deepEqual(await drawerShown(cold.page), { open: true, list: 'shared' })
      assert.deepEqual(cold.errors, [])
    } finally { await cold.context.close() }
  })
}

async function openSheetFromChatMenu(page) {
  await page.locator('[data-chat-id="trip"] .chat__msg--user').first().waitFor({ timeout: 60000 })
  await settled(page)
  await page.locator('button[aria-label^="Chat options"]:visible').first().click()
  await page.getByRole('button', { name: /^Share/ }).click()
  await page.getByRole('dialog', { name: 'Share chat' }).waitFor()
  await settled(page)
}

test('the sharing sheet says what sharing gives before the first invitation', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&sheet=empty')
  try {
    await openSheetFromChatMenu(page)
    const dialog = page.getByRole('dialog', { name: 'Share chat' })
    const text = await dialog.innerText()
    for (const words of ['read what is said in this chat', 'not the steps behind them', 'write to your agent', 'your subscription', 'connected accounts', 'Approvals, keys and restarts stay yours', 'Everything already in this chat becomes readable by anyone with the link']) {
      assert.ok(text.includes(words), `the sheet says: ${words}`)
    }
    assert.equal(await page.locator('.chat .chat-share-sheet').count(), 1, 'opened from the chat, the sheet covers the chat pane')
    assertLevel(await rowCentres(page, '.chat-share__switch-row', '.share-way__icon, .share-way__copy, button[role="switch"]'), 'the public link row')
    // On a phone the Invite button takes its own full-width line (the project
    // People rule), so the field and the button are measured, not paired.
    await shot(page, 'sheet-426-empty')

    // @carol's Möbius cannot take it: the owner gets a one-use join link to send.
    await dialog.getByRole('textbox', { name: 'Their Möbius @handle' }).fill('carol')
    await dialog.getByRole('button', { name: 'Invite' }).click()
    await dialog.getByRole('textbox', { name: 'Join link' }).waitFor()
    assert.equal(await dialog.getByRole('textbox', { name: 'Join link' }).inputValue(), 'https://mobius.example/join-chat#join-secret-1')
    assert.doesNotMatch(await dialog.innerText(), /read what is said in this chat|not the steps behind them/, 'the explanation steps aside once someone is invited')

    await dialog.getByRole('switch').click()
    await dialog.getByRole('textbox', { name: 'Public link' }).waitFor()
    assert.deepEqual(await page.evaluate(() => window.shareCalls), [{ add: '@carol' }, { link: true }])
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('the sharing sheet lists people and the live public link', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&sheet=people')
  try {
    await openSheetFromChatMenu(page)
    const dialog = page.getByRole('dialog', { name: 'Share chat' })
    const people = await dialog.getByRole('list', { name: 'People in this chat' }).innerText()
    assert.match(people, /@alice[\s\S]*Joined/)
    assert.match(people, /@bob[\s\S]*Invited by link/)
    assert.equal(await dialog.getByRole('button', { name: 'Make a join link for @bob' }).count(), 1)
    assert.equal(await dialog.getByRole('button', { name: 'Make a join link for @alice' }).count(), 0,
      'someone whose own Möbius joined needs no link')
    assertLevel(await rowCentres(page, '.chat-share-sheet .share-people > li', '.share-avatar, .share-people__who, .share-icon-button'), 'a person row')
    await shot(page, 'sheet-426-people')
  } finally { await context.close() }
  {
    const { context: linked, page: linkPage } = await open('chat=trip&sheet=link')
    try {
      await openSheetFromChatMenu(linkPage)
      const dialog = linkPage.getByRole('dialog', { name: 'Share chat' })
      assert.equal(await dialog.getByRole('textbox', { name: 'Public link' }).inputValue(), 'https://mobius.example/view-chat#pub-token-1')
      assertLevel(await rowCentres(linkPage, '.chat-share__link-body .share-link', '.m-input, .m-btn'), 'the link row')
      assert.equal(await linkPage.locator('.chat-share__link-body').evaluate(node => getComputedStyle(node).borderTopWidth), '0px',
        'the link belongs to its switch, with no line between them')
      await shot(linkPage, 'sheet-426-link')
      // Off, then on again: a new address.
      await dialog.getByRole('switch').click()
      await dialog.getByRole('textbox', { name: 'Public link' }).waitFor({ state: 'detached' })
      await dialog.getByRole('switch').click()
      await dialog.getByRole('textbox', { name: 'Public link' }).waitFor()
      assert.equal(await dialog.getByRole('textbox', { name: 'Public link' }).inputValue(), 'https://mobius.example/view-chat#pub-token-2')
    } finally { await linked.close() }
  }
  assert.deepEqual(errors, [])
})

test('someone whose access ended by itself can be invited back from their row', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&sheet=ended')
  try {
    await openSheetFromChatMenu(page)
    const dialog = page.getByRole('dialog', { name: 'Share chat' })
    await dialog.getByText('Access ended').waitFor()
    await dialog.getByRole('button', { name: 'Make a join link for @alice' }).click()
    await dialog.getByRole('textbox', { name: 'Join link for @alice' }).waitFor()
    await shot(page, 'sheet-426-ended')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

const receivedRow = page => page.locator('#drawer-list-panel').getByRole('button', { name: /Book club/ })

test('a chat from someone else is listed and opens like the owner’s own', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&received=1', { width: 1280 })
  try {
    await openSidebar(page)
    // Under Chats, by the owner's own last activity in it, saying whose it is.
    assert.deepEqual(await rowTitles(page), ['Meeting notes', 'Book club', 'Reading list'])
    assert.equal(await receivedRow(page).getByRole('img', { name: '@alice' }).locator('img').count(), 1, 'with their picture')
    assertLevel(await rowCentres(page, '#drawer-list-panel .drawer__item', '.drawer__item-text, .person-picture'), 'a Chats row')
    await receivedRow(page).click()
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached' })
    await settled(page)
    const layout = await page.evaluate(() => {
      const chat = document.querySelector('.received-chat').getBoundingClientRect()
      return { left: Math.round(chat.left), width: chat.width, sidebar: Math.round(document.getElementById('navigation-drawer').getBoundingClientRect().right) }
    })
    assert.equal(layout.left, layout.sidebar, 'the chat sits beside the sidebar')
    assert.ok(layout.width > 600, 'and fills the rest')
    assert.equal(await receivedRow(page).getAttribute('aria-current'), 'page')
    await shot(page, 'received-1280-open')
    // Back returns to the chat before it, and Forward to this one.
    await page.goBack()
    await page.locator('[data-chat-id="notes"] .chat__msg--user').first().waitFor()
    assert.equal(await receivedRow(page).getAttribute('aria-current'), null)
    await receivedRow(page).click()
    await page.waitForFunction(() => document.querySelector('.received-chat').getBoundingClientRect().width > 600)
    // A later visit comes back to it.
    await page.goto(`${shell.origin}/shell/?received=1`)
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached', timeout: 60000 })
    await settled(page)
    assert.equal(await receivedRow(page).getAttribute('aria-current'), 'page')
    // Its menu offers only what a guest can do; leaving takes the chat and its tab away.
    await receivedRow(page).click({ button: 'right' })
    assert.deepEqual(await page.getByRole('menu').getByRole('menuitem').allInnerTexts(), ['Copy name', 'Leave'])
    await shot(page, 'received-1280-menu')
    await page.getByRole('menuitem', { name: 'Leave' }).click()
    await page.getByRole('alertdialog').getByRole('button', { name: 'Leave' }).click()
    await receivedRow(page).waitFor({ state: 'detached' })
    await page.locator('.received-chat').waitFor({ state: 'detached' })
    await settled(page)
    await shot(page, 'received-1280-left')
    assert.ok(await page.locator('textarea:visible').count() > 0, 'a chat to write in shows where it was')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a chat from someone else whose access ended says how to get back in', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&received=1')
  try {
    await openSidebar(page)
    await page.getByRole('tab', { name: 'Shared' }).click()
    await receivedRow(page).click()
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached' })
    await page.evaluate(() => window.frameReady())
    await page.getByRole('heading', { name: 'Your access to this chat has ended' }).waitFor()
    await page.getByText('Ask @alice to invite you again, or choose Leave in its sidebar menu to take it off your lists.').waitFor()
    await settled(page)
    await shot(page, 'received-426-ended')
    await page.getByRole('button', { name: 'Try again' }).click()
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached' })
    // Leaving from that screen, as it suggests, closes it.
    await page.evaluate(() => window.frameReady())
    await page.getByRole('heading', { name: 'Your access to this chat has ended' }).waitFor()
    if (!(await receivedRow(page).isVisible())) await page.getByRole('button', { name: 'Toggle navigation' }).click()
    await settled(page)
    await receivedRow(page).click({ button: 'right' })
    await page.getByRole('menuitem', { name: 'Leave' }).click()
    await page.getByRole('alertdialog').getByRole('button', { name: 'Leave' }).click()
    await page.locator('.received-chat, .received-chat__ended').waitFor({ state: 'detached' })
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a chat from someone else says when their Möbius isn’t answering, and keeps trying', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&received=1', { width: 1280 })
  try {
    await openSidebar(page)
    await page.evaluate(() => { window.hostDown = true })
    await receivedRow(page).click()
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached' })
    await page.evaluate(() => window.frameReady())
    await page.getByText('@alice’s Möbius isn’t answering. Still trying…').waitFor()
    await shot(page, 'received-1280-waiting')
    // Its next try is answered, here with the access having ended.
    await page.evaluate(() => { window.hostDown = false })
    await page.getByRole('heading', { name: 'Your access to this chat has ended' }).waitFor()
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a chat from someone else says so when the list of them can’t be read, and can be tried again', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&received=1', { width: 1280 })
  try {
    await openSidebar(page)
    await receivedRow(page).click()
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached' })
    await settled(page)
    // The next visit has its tab but no saved list, and can't read one.
    await page.goto(`${shell.origin}/vendor/fonts/mobius-fonts.css`)
    await page.evaluate(async () => {
      for (const { name } of await indexedDB.databases()) {
        await new Promise(done => { const gone = indexedDB.deleteDatabase(name); gone.onsuccess = gone.onerror = gone.onblocked = done })
      }
    })
    await page.goto(`${shell.origin}/shell/?received=1&invites-down=1`)
    await page.getByRole('heading', { name: 'The chat couldn’t open' }).waitFor({ timeout: 60000 })
    await page.evaluate(() => { window.invitesDown = false })
    await page.getByRole('button', { name: 'Try again' }).click()
    await page.locator('.received-chat__frame iframe').waitFor({ state: 'attached' })
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a refused chat shows why instead of sharing controls', { skip }, async () => {
  const { context, page } = await open('chat=trip&sheet=refused')
  try {
    await openSheetFromChatMenu(page)
    const dialog = page.getByRole('dialog', { name: 'Share chat' })
    await dialog.getByText('This chat belongs to a project.').waitFor()
    assert.equal(await dialog.getByRole('switch').count(), 0)
    assert.equal(await dialog.getByRole('button', { name: 'Invite' }).count(), 0)
  } finally { await context.close() }
})

test('the sidebar row menu opens the same sheet over the window', { skip }, async () => {
  const { context, page, errors } = await open('chat=notes&sheet=people', { width: 1280, height: 860 })
  try {
    await openSidebar(page)
    await page.getByRole('tab', { name: 'Shared' }).click()
    await page.locator('#drawer-list-panel .drawer__item', { hasText: 'Weekend in Lisbon' }).click({ button: 'right' })
    await page.getByRole('menuitem', { name: 'Share chat' }).click()
    const dialog = page.getByRole('dialog', { name: 'Share chat' })
    await dialog.getByText('@alice').waitFor()
    assert.equal(await page.locator('.chat .chat-share-sheet').count(), 0, 'not inside a chat pane')
    assert.equal(await page.locator('.overlay-layer--window.chat-share-sheet').count(), 1)
    await shot(page, 'sheet-1280-from-sidebar')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

// Each queued row: whose it is and which controls it offers this viewer.
const queuedRows = async page => {
  await page.locator('.queued__hdr').click()
  return page.locator('.queued__row').evaluateAll(rows => rows.map(row => ({
    author: row.querySelector('.queued__author-picture')?.getAttribute('aria-label') || '',
    edit: !!row.querySelector('[aria-label="Edit queued message"]'),
    cancel: !!row.querySelector('[aria-label="Cancel queued message"]'),
  })))
}

const bubbles = page => page.evaluate(() => [...document.querySelectorAll('[data-chat-id="trip"] .chat__msg--user, .chat-embed .chat__msg--user')].map(row => ({
  author: row.querySelector('.chat__author, .chat__author-picture')?.getAttribute('aria-label') || '',
  others: row.classList.contains('chat__msg--others'),
  text: row.querySelector('.chat__text--user')?.textContent.trim() || '',
})))

test('the owner sees who wrote each message, with a guest’s on the other side', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&sheet=people')
  try {
    await page.locator('[data-chat-id="trip"] .chat__author-picture').first().waitFor({ timeout: 60000 })
    await settled(page)
    assert.deepEqual((await bubbles(page)).map(({ author, others }) => [author, others]), [
      ['', false], ['@alice', true], ['', false],
    ])
    await page.getByRole('button', { name: /With @alice and @bob/ }).waitFor()
    // The owner removes a guest's queued message but never rewrites it.
    assert.deepEqual(await queuedRows(page), [
      { author: '', edit: true, cancel: true }, { author: '@alice', edit: false, cancel: true },
    ])
    await shot(page, 'chat-426-owner')
    await page.getByRole('button', { name: /With @alice and @bob/ }).click()
    await page.getByRole('dialog', { name: 'Share chat' }).waitFor()
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a guest’s message is on their own side from the moment it is sent', { skip }, async () => {
  const { context, page, errors } = await open('as=guest&sending=1')
  try {
    await page.locator('.chat-embed .chat__author-picture').first().waitFor({ timeout: 60000 })
    await settled(page)
    await page.locator('.chat__editor-content').fill('I can book the train.')
    await page.getByRole('button', { name: /^Send/ }).click()
    await page.locator('.chat__msg--user', { hasText: 'I can book the train.' }).waitFor()
    assert.deepEqual((await bubbles(page)).at(-1), { author: '', others: false, text: 'I can book the train.' })
    await shot(page, 'chat-426-guest-sending')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('the line naming who is in a shared chat never pushes the conversation down when it arrives', { skip }, async () => {
  for (const query of ['as=guest', 'chat=trip&sheet=people']) {
    let release
    const held = new Promise(done => { release = done })
    const { context, page, errors } = await open(query, {
      // The line's own code comes over a slow connection, after the messages.
      prepare: page => page.route('**/SharedChatPeopleLine.jsx*', async route => { await held; await route.continue() }),
    })
    try {
      await page.locator('.chat__msg').last().waitFor({ timeout: 60000 })
      await settled(page)
      assert.equal(await page.locator('.chat__people-line').count(), 0)
      const tops = () => page.locator('.chat__msg').evaluateAll(rows => rows.map(row => Math.round(row.getBoundingClientRect().top)))
      const before = await tops()
      release()
      await page.locator('.chat__people-line:visible').first().waitFor()
      await settled(page)
      assert.deepEqual(await tops(), before, query)
      assert.deepEqual(errors, [])
    } finally { release(); await context.close() }
  }
})

test('a guest sees the owner’s messages as someone else’s and their own on the right', { skip }, async () => {
  const { context, page, errors } = await open('as=guest')
  try {
    await page.locator('.chat-embed .chat__author-picture').first().waitFor({ timeout: 60000 })
    await settled(page)
    assert.deepEqual((await bubbles(page)).map(({ author, others }) => [author, others]), [
      ['@sam', true], ['', false], ['@sam', true],
    ])
    assert.equal(await page.locator('.chat__people-line').getByRole('img', { name: '@sam' }).count(), 1, 'the people line shows the owner, read only')
    // Tapping their message says who wrote it, with the time.
    await page.locator('.chat__msg--others .chat__text--user').first().click()
    await page.locator('.chat__msg-meta--visible', { hasText: '@sam' }).waitFor()
    await shot(page, 'chat-426-guest-tapped')
    assert.equal(await page.getByRole('button', { name: /Sharing$/ }).count(), 0)
    // A guest changes only their own queued message; the owner's is named.
    assert.deepEqual(await queuedRows(page), [
      { author: '@sam', edit: false, cancel: false }, { author: '', edit: true, cancel: true },
    ])
    await shot(page, 'chat-426-guest')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a guest is told that the agent worked, never on what', { skip }, async () => {
  const note = 'I’ll look up the trains first.'
  const foldOf = page => page.locator('.chat__reply-fold').first()
  const guest = await open('as=guest&work=1')
  try {
    await foldOf(guest.page).waitFor({ timeout: 60000 })
    await settled(guest.page)
    assert.equal((await foldOf(guest.page).innerText()).trim(), 'Worked for 2 min')
    await shot(guest.page, 'work-426-guest')
    await foldOf(guest.page).getByRole('button').click()
    await guest.page.getByText(note).waitFor()
    assert.equal(await guest.page.locator('.chat__reply-fold-body .chat__activity').count(), 0)
    await shot(guest.page, 'work-426-guest-open')
    // What this screen can't have, it never asks for.
    assert.deepEqual(await guest.page.evaluate(() => window.refusedReads || []), [])
    assert.deepEqual(guest.errors, [])
  } finally { await guest.context.close() }
  const owner = await open('chat=trip&work=1')
  try {
    await foldOf(owner.page).waitFor({ timeout: 60000 })
    await settled(owner.page)
    assert.equal((await foldOf(owner.page).innerText()).trim(), 'Worked for 2 min · 4 steps')
    await foldOf(owner.page).getByRole('button').click()
    await owner.page.locator('.chat__reply-fold-body .chat__activity').first().waitFor()
    await shot(owner.page, 'work-426-owner-open')
  } finally { await owner.context.close() }
})

test('a guest watches a reply arrive with one plain line while the agent works', { skip }, async () => {
  const { context, page, errors } = await open('as=guest&live=1')
  const lines = () => page.locator('.chat__msg--assistant .chat__activity').evaluateAll(rows => rows.map(row => [
    row.querySelector('.chat__activity-label-text').textContent, row.classList.contains('chat__activity--running')]))
  const send = event => page.evaluate(sent => window.chatEvent(sent), event)
  const answer = 'The 18:41 from Sintra gets you back for dinner.'
  try {
    await page.getByText('Which train back on Sunday?').waitFor({ timeout: 60000 })
    await page.waitForFunction(() => { try { window.chatEvent({ type: 'catch_up_done' }); return true } catch { return false } })
    await send({ type: 'work', minor: true })
    await page.getByText('Working', { exact: true }).first().waitFor()
    await send({ type: 'work' })
    await send({ type: 'text', content: 'Looking at Sunday’s trains.' })
    await page.getByText('Looking at Sunday’s trains.').waitFor()
    await send({ type: 'work' })
    await page.waitForFunction(() => document.querySelectorAll('.chat__msg--assistant .chat__activity').length === 2)
    assert.deepEqual(await lines(), [['Worked', false], ['Working', true]])
    await page.locator('.chat__msg--assistant .chat__activity').last().scrollIntoViewIfNeeded()
    await page.getByRole('button', { name: /latest/i }).click().catch(() => {})
    await settled(page)
    await shot(page, 'work-426-guest-live')
    await send({ type: 'text', content: answer })
    await page.getByText(answer).waitFor()
    await page.waitForFunction(() => !document.querySelector('.chat__msg--assistant .chat__activity--running'))
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

// Who reads a guest's own agent, and what they call it.
for (const [who, query, label, width] of [
  ['the owner', 'chat=trip&agent=1', '@alice’s agent', 426],
  ['the owner on a desktop', 'chat=trip&agent=1', '@alice’s agent', 1280],
  ['its own person', 'as=guest&agent=1', 'Your agent', 426],
  ['the public page', 'page=public&agent=1', '@alice’s agent', 426],
]) {
  test(`${who} sees another Möbius’s agent as neither a person nor the chat’s agent`, { skip }, async () => {
    const { context, page, errors } = await open(query, { width })
    const row = page.locator('.chat__msg--user', { hasText: 'I checked Alice’s calendar' })
    try {
      await row.waitFor({ timeout: 60000 })
      await settled(page)
      assert.equal(await row.locator('.chat__author').textContent(), label)
      assert.match(await row.getAttribute('class'), /chat__msg--others/, 'on the reply side, outlined')
      assert.equal(await row.locator('strong').textContent(), '27–29 March', 'it writes Markdown')
      assert.equal(await row.locator('li').count(), 2)
      const box = await row.locator('.chat__text--user').boundingBox()
      assert.ok(box.x >= 0 && box.x + box.width <= width, 'the bubble fits the screen')
      await row.scrollIntoViewIfNeeded()
      await shot(page, `agent-${width}-${who.replace(/\W+/g, '-')}`)
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  })
}

for (const [who, query, label, width] of [
  ['the owner', 'chat=trip', 'Notes from @alice’s agent', 360],
  ['the owner on a desktop', 'chat=trip', 'Notes from @alice’s agent', 1280],
  ['its own person', 'as=guest', 'Notes from your agent', 390],
]) {
  test(`${who} follows what a guest’s agent notes while it works, as quiet lines under its name`, { skip }, async () => {
    const { context, page, errors } = await open(query, { width })
    const notes = ['Checked the calendar: free 27–29 March', 'Compared 4 hotels near the station: 2 fit the budget and can still be cancelled for free a week before']
    try {
      await page.getByText('Two nights in a guesthouse', { exact: false }).waitFor({ timeout: 60000 })
      await settled(page)
      for (const note of notes) {
        await page.evaluate(text => window.agentSays(text, 'guest_agent_note'), note)
        await page.getByText(note).waitFor()
      }
      await page.evaluate(() => window.agentSays('You’re free **27–29 March**, and 2 hotels fit the budget.'))
      await page.getByText('and 2 hotels fit the budget.').waitFor()
      await settled(page)
      assert.deepEqual(await page.locator('.chat__author').allInnerTexts().then(all => all.slice(-2)), [label, label.replace('Notes from ', '').replace('your', 'Your')])
      const drawn = await page.locator('.chat__note').evaluateAll(all => all.map(note => {
        const box = note.getBoundingClientRect()
        return { top: box.top, bottom: box.bottom, left: box.left, right: box.right, size: parseFloat(getComputedStyle(note).fontSize) }
      }))
      assert.equal(drawn.length, 2)
      assert.ok(Math.abs(drawn[1].top - drawn[0].bottom) <= 1 && drawn[0].left === drawn[1].left, 'one list, on one rail')
      assert.ok(drawn.every(note => note.left >= 0 && note.right <= width))
      const answer = await page.locator('.chat__msg--others .chat__text--user').last().evaluate(node => parseFloat(getComputedStyle(node).fontSize))
      assert.ok(drawn[0].size < answer, 'quieter than the answer')
      await page.getByText('and 2 hotels fit the budget.').scrollIntoViewIfNeeded()
      await shot(page, `notes-${width}`)
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  })
}

test('what a guest’s agent says appears without a reload, also while a reply is being written', { skip }, async () => {
  const idle = await open('chat=trip')
  try {
    await idle.page.getByText('Two nights in a guesthouse', { exact: false }).waitFor({ timeout: 60000 })
    await settled(idle.page)
    // What looks like a tag or a runnable block is shown as text, never applied.
    await idle.page.evaluate(() => window.agentSays('Her card <b>works</b> there.\n\n```mobius-live Card\n<p>hello</p>\n```'))
    await idle.page.getByText('Her card <b>works</b> there.').waitFor()
    await idle.page.getByText('<p>hello</p>').waitFor()
    assert.equal(await idle.page.locator('[data-chat-id="trip"] iframe').count(), 0)
    assert.deepEqual(idle.errors, [])
  } finally { await idle.context.close() }
  for (const query of ['chat=trip&live=1', 'as=guest&live=1']) {
    const { context, page, errors } = await open(query)
    const send = event => page.evaluate(sent => window.chatEvent(sent), event)
    try {
      await page.getByText('Which train back on Sunday?').waitFor({ timeout: 60000 })
      await page.waitForFunction(() => { try { window.chatEvent({ type: 'catch_up_done' }); return true } catch { return false } })
      await send({ type: 'text', content: 'The 18:41 from Sintra' })
      await page.getByText('The 18:41 from Sintra').waitFor()
      await page.evaluate(() => window.agentSays('Alice’s pass covers that train.'))
      await page.getByText('Alice’s pass covers that train.').waitFor()
      // The reply goes on where it was, once, below what arrived.
      await send({ type: 'text', content: ' gets you back for dinner.' })
      const reply = page.getByText('The 18:41 from Sintra gets you back for dinner.')
      await reply.waitFor()
      assert.equal(await reply.count(), 1)
      const top = async locator => (await locator.boundingBox()).y
      assert.ok(await top(page.getByText('Alice’s pass covers that train.')) < await top(reply), query)
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  }
})

for (const width of [390, 1280]) {
  test(`what a guest and their agent say below a paused reply leaves the owner’s Resume working (${width}px)`, { skip }, async () => {
    const { context, page, errors } = await open('chat=trip&paused=1', { width })
    try {
      await page.getByText('You’re free 27–29 March.').waitFor({ timeout: 60000 })
      await settled(page)
      const resume = page.locator('.chat__msg--assistant').getByRole('button', { name: 'Resume' })
      assert.equal(await resume.count(), 1)
      await resume.scrollIntoViewIfNeeded()
      await shot(page, `paused-${width}`)
      await resume.click()
      await page.getByText('Booked: two nights near Graça.').waitFor()
      await settled(page)
      // The pause stays where it happened, as a record nobody can press.
      assert.equal(await resume.count(), 0)
      const top = async text => (await page.getByText(text, { exact: false }).first().boundingBox()).y
      assert.ok(await top('Paused') < await top('Which weekend am I free?'))
      await shot(page, `resumed-${width}`)
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  })
}

test('a guest’s message names them for the owner even when only theirs are loaded', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&sheet=people&alone=1')
  try {
    await page.locator('[data-chat-id="trip"] .chat__msg--user').first().waitFor({ timeout: 60000 })
    await settled(page)
    assert.deepEqual((await bubbles(page)).map(({ author, others }) => [author, others]), [['@alice', true]])
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('before anyone writes, a shared chat shows its people at the top, clear of the composer', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&sheet=people&new=1')
  try {
    const chat = page.locator('.shell__view--active[data-chat-id="trip"] .chat--empty')
    for (const name of ['@alice', '@bob']) await chat.locator('.chat__people').getByRole('img', { name }).waitFor({ timeout: 60000 })
    await settled(page)
    await shot(page, 'new-426')
    const { line, body, foot } = await chat.evaluate(node => {
      const edges = box => ({ top: box.top, bottom: box.bottom })
      return {
        line: edges(node.querySelector('.chat__people').getBoundingClientRect()),
        body: edges(node.getBoundingClientRect()),
        foot: edges(node.querySelector('.chat__foot').getBoundingClientRect()),
      }
    })
    assert.ok(Math.abs(line.top - body.top) <= 1, `the line opens the chat (${line.top} vs ${body.top})`)
    assert.ok(line.bottom <= foot.top, `the composer does not cover it (${line.bottom} vs ${foot.top})`)
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

for (const [card, words, choice] of [['approval', 'Send “Trip dates”', 'Deny'], ['key', 'Allow a new key', 'Not now']]) {
  test(`a guest sees the owner’s open ${card} card but no way to answer it`, { skip }, async () => {
    const asked = page => page.locator('.qcard', { hasText: words })
    const guest = await open(`as=guest&card=${card}`)
    try {
      await asked(guest.page).waitFor({ timeout: 60000 })
      await settled(guest.page)
      assert.ok((await asked(guest.page).innerText()).includes('Only the chat’s owner can answer this'))
      assert.equal(await asked(guest.page).locator('.qcard__submit, textarea, input').count(), 0)
      assert.equal(await asked(guest.page).getByRole('radio', { disabled: false }).count(), 0)
      await shot(guest.page, `card-426-guest-${card}`)
      assert.deepEqual(guest.errors, [])
    } finally { await guest.context.close() }
    const owner = await open(`chat=trip&card=${card}`)
    try {
      await asked(owner.page).waitFor({ timeout: 60000 })
      await settled(owner.page)
      assert.ok(!(await asked(owner.page).innerText()).includes('Only the chat’s owner'))
      assert.equal(await asked(owner.page).getByRole('radio', { name: choice, disabled: false }).count(), 1)
      assert.equal(await asked(owner.page).locator('.qcard__submit').count(), 1)
    } finally { await owner.context.close() }
  })
}

// Each entry of the open block: who it is for, and what can be pressed in it.
const asked = page => page.locator('.owner-requests__entry').evaluateAll(entries => entries.map(entry => [
  entry.querySelector('.owner-requests__who')?.textContent,
  entry.querySelectorAll('.qcard__opt-choice[tabindex="0"], textarea:not(:disabled):not([readonly]), .qcard__attach:not([aria-disabled="true"])').length > 0,
]))
for (const { who, query, labels, theirs, others } of [
  { who: 'the owner', query: 'chat=trip&asks=open', theirs: 'card', others: 'diet',
    labels: [['For @alice', false], ['For you', true], ['For anyone', true]] },
  { who: 'a guest', query: 'as=guest&asks=open', theirs: 'diet', others: 'card',
    labels: [['For you', true], ['For @sam', false], ['For anyone', true]] },
]) {
  test(`${who} answers their own questions and anyone’s, and only sees another person’s`, { skip }, async () => {
    const { context, page, errors } = await open(query)
    const entry = id => page.locator(`[data-request-id="${id}"]`)
    try {
      await entry('train').waitFor({ timeout: 60000 })
      await settled(page)
      assert.deepEqual(await asked(page), labels)
      assert.equal(await entry(theirs).getByTitle('Attach a photo or file').count(), 1, 'a file can go with their own answer')
      // Greyed, in the theme's muted text colour, so its words stay legible.
      const inks = id => entry(id).locator('.qcard__text, .qcard__opt-label').evaluateAll(nodes => [...new Set(nodes.map(node => {
        let opacity = 1
        for (let at = node; at; at = at.parentElement) opacity *= Number(getComputedStyle(at).opacity)
        return `${getComputedStyle(node).color} ${opacity}`
      }))])
      assert.deepEqual(await inks(others), ['rgb(168, 168, 168) 1'])
      assert.deepEqual(await inks(theirs), ['rgb(245, 245, 245) 1'])
      await shot(page, `asks-426-${who === 'a guest' ? 'guest' : 'owner'}`)
      // A press on the other person's question picks and sends nothing.
      await page.evaluate(id => {
        const node = document.querySelector(`[data-request-id="${id}"]`)
        for (const part of [...node.querySelectorAll('.owner-requests__opt, .qcard__opt-choice, .qcard__attach'), node]) part.click()
      }, others)
      const submit = page.locator('.owner-requests .qcard__submit')
      assert.equal(await submit.isDisabled(), true)
      await entry('train').getByRole('radio', { name: '18:40' }).click()
      assert.equal(await submit.innerText(), 'Submit 1 of 2 answers')
      await submit.click()
      await page.waitForFunction(() => window.answersSent.length === 1)
      assert.deepEqual(await page.evaluate(() => window.answersSent[0].map(item => item.request_id)), ['train'])
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  })
}

test('words typed for a question that goes to someone else move to the message box', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&asks=open')
  const entry = id => page.locator(`[data-request-id="${id}"]`)
  const composer = page.getByRole('textbox', { name: 'Message Möbius' })
  try {
    await entry('train').waitFor({ timeout: 60000 })
    await settled(page)
    await entry('card').locator('textarea').fill('The blue one, but ask Alice first.')
    await entry('train').getByRole('radio', { name: '17:10' }).click()
    await page.evaluate(() => window.askInstead('card', { role: 'guest', handle: '@alice' }))
    await page.waitForFunction(() => document.querySelector('[data-request-id="card"] .owner-requests__who')?.textContent === 'For @alice')
    assert.equal(await composer.innerText(), 'The blue one, but ask Alice first.')
    assert.equal(await entry('card').locator('textarea').inputValue(), '')
    // The other question keeps its pick, and a second change moves nothing twice.
    assert.equal(await entry('train').getByRole('radio', { name: '17:10' }).getAttribute('aria-checked'), 'true')
    await page.evaluate(() => window.askInstead('card', { role: 'guest', handle: '@bob' }))
    await page.waitForFunction(() => document.querySelector('[data-request-id="card"] .owner-requests__who')?.textContent === 'For @bob')
    assert.equal(await composer.innerText(), 'The blue one, but ask Alice first.')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('a Goal says whose answer it waits for', { skip }, async () => {
  const { context, page, errors } = await open('chat=trip&asks=open&goal=1')
  try {
    await page.locator('.chat__progress-rail', { hasText: 'Goal · Waiting for @alice' }).waitFor({ timeout: 60000 })
    await shot(page, 'goal-426-owner')
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('an answer says who gave it, to everyone in the chat', { skip }, async () => {
  for (const [query, name, expected] of [
    ['chat=trip&asks=answered', 'owner', ['@alice answered', 'You answered']],
    ['as=guest&asks=answered', 'guest', ['You answered', '@sam answered']],
  ]) {
    const { context, page, errors } = await open(query)
    try {
      await page.locator('.owner-requests--record').nth(1).waitFor({ timeout: 60000 })
      await settled(page)
      assert.deepEqual(await page.locator('.owner-requests--record .owner-requests__who').allInnerTexts(), expected)
      assert.deepEqual(await page.locator('.owner-requests--record [aria-checked="true"]').allInnerTexts(), ['1\nNo fish', '2\n18:40'])
      await shot(page, `answered-426-${name}`)
      assert.deepEqual(errors, [])
    } finally { await context.close() }
  }
})

test('a join link whose answer was lost is tried again with the same key, also after a reload', { skip }, async () => {
  const { context, page, errors } = await open('page=join')
  try {
    await page.getByRole('heading', { name: 'The chat couldn’t open' }).waitFor({ timeout: 60000 })
    assert.equal(await page.evaluate(() => location.hash), '', 'the secret is out of the address')
    const kept = await page.evaluate(() => JSON.parse(sessionStorage.getItem('mobius:chat-guest-join')))
    assert.deepEqual(kept, { secret: 'join-secret-1', key: await page.evaluate(() => window.joinKeys[0]) })
    await page.getByRole('button', { name: 'Try again' }).click()
    await page.getByText('You’re @alice').waitFor()
    const [first, second] = await page.evaluate(() => window.joinKeys)
    assert.equal(second, first)
    assert.equal(await page.evaluate(() => JSON.parse(sessionStorage.getItem('mobius:chat-guest-pass')).chatId), 'trip',
      'the chat the link is for opens, not one this tab had before')
    assert.equal(await page.evaluate(() => sessionStorage.getItem('mobius:chat-guest-join')), null, 'a settled join is forgotten')
    // Each opening asks with the newest pass, and this tab keeps the fresh one.
    for (const round of [1, 2]) {
      await page.evaluate(() => window.frameReady())
      await page.waitForFunction(count => window.passesSent.length === count, round)
    }
    assert.deepEqual(await page.evaluate(() => window.passesSent), ['Bearer guest-pass', 'Bearer pass-1'])
    assert.deepEqual(await page.evaluate(() => JSON.parse(sessionStorage.getItem('mobius:chat-guest-pass'))),
      { pass: 'pass-2', chatId: 'trip', handle: '@alice' })
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})

test('the public page shows the chat without a credential and reads it again on change', { skip }, async () => {
  const { context, page, errors } = await open('page=public')
  const asked = []
  await context.route('**/api/public-chats/*/media/*', route => {
    asked.push(new URL(route.request().url()).pathname + new URL(route.request().url()).search)
    return route.fulfill({ contentType: 'image/svg+xml', body: ROUTE_MAP })
  })
  try {
    await page.getByRole('heading', { name: 'Weekend in Lisbon' }).waitFor({ timeout: 60000 })
    await page.getByText('Pena Palace', { exact: false }).waitFor()
    assert.deepEqual(await page.locator('.public-chat .chat__author').allTextContents(), ['@sam', '@alice', '@sam'])
    assert.equal(await page.evaluate(() => window.publicSentCredential || false), false, 'no token is sent')
    assert.equal(await page.evaluate(() => Object.keys(localStorage).filter(key => key === 'token').length), 0)
    // The picture stands once, where the reply put it, with its description.
    const picture = page.getByRole('img', { name: 'The route through the old town' })
    await picture.waitFor()
    await page.locator('.md-image-frame[data-preview-state="loaded"]').waitFor()
    assert.equal(await page.locator('.public-chat img').count(), 1)
    assert.equal(await page.getByText('Loading image…').count(), 0)
    assert.deepEqual(asked, ['/api/public-chats/pub-token-1/media/route.png'], 'its address carries no token')
    assert.ok((await picture.boundingBox()).y < (await page.getByText('The green line is the walk.').boundingBox()).y)
    await shot(page, 'public-426')
    const reads = await page.evaluate(() => window.publicReads)
    await page.evaluate(() => window.publicChanged())
    await page.getByText('Booked the train tickets.').waitFor()
    assert.equal(await page.evaluate(() => window.publicReads), reads + 1)
    assert.deepEqual(errors, [])
  } finally { await context.close() }
})
