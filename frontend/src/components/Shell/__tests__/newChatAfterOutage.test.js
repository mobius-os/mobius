// The first message of a new chat can outlive a connection outage: it is kept on
// the device and sent later. That chat is then used, so the next New chat must
// open a fresh one and never show the earlier conversation on the way. Nor may it
// when the first send's reply is still outstanding and the drawer list does not
// show the chat as used yet. A New chat that could not start keeps its id and
// text across a reload. The real App runs in Chromium over an in-page fake
// backend (builderSwitchPin.fixture.jsx), which forgets created chats on reload.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from '../../ChatView/__tests__/ownerMountHarness.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'the mounted new chat test')
const { skip } = shell

const painted = '[data-chat-surface="painted"]'
const EARLIER = 'What grows in shade?'

async function fromDrawer(page, item) {
  await page.getByRole('button', { name: 'Toggle navigation', exact: true }).tap()
  await page.locator('.drawer--open').waitFor()
  await settled(page)
  await page.locator('.drawer').getByText(item, { exact: true }).first().tap()
}

// Opens a phone page on `pin` and hands it to `run`.
async function onPhone(run) {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${painted}[data-chat-id="pin"] [data-key="a7"]`, { timeout: 60000 })
    await settled(page)
    await run(page)
  } finally { await context.close() }
}

// Presses New chat. `run` gets the page, the blank chat now showing and its id.
async function onBlankChat(run) {
  return onPhone(async page => {
    await fromDrawer(page, 'New chat')
    const blank = page.locator(`${painted}:not([data-chat-id="pin"])`)
    await blank.locator('.chat__editor-content').waitFor()
    await settled(page)
    await run(page, blank, await blank.getAttribute('data-chat-id'))
  })
}

const intent = page => page.evaluate(() => JSON.parse(sessionStorage.getItem('new-chat-intent')))

// Returns to `pin`, presses New chat and records every chat painted until the
// new one has settled.
async function assertNewChatNeverShows(page, earlier) {
  await fromDrawer(page, 'Garden plan')
  await page.waitForSelector(`${painted}[data-chat-id="pin"]`)
  await settled(page)
  await page.evaluate(selector => {
    window.seen = new Set()
    const tick = () => {
      for (const node of document.querySelectorAll(selector)) window.seen.add(node.dataset.chatId)
      requestAnimationFrame(tick)
    }
    requestAnimationFrame(tick)
  }, painted)
  await fromDrawer(page, 'New chat')
  await page.waitForFunction(([selector, old]) => {
    const id = document.querySelector(selector)?.dataset.chatId
    return id && id !== 'pin' && id !== old
  }, [painted, earlier])
  await settled(page)
  const seen = await page.evaluate(() => [...window.seen])
  assert.ok(!seen.includes(earlier), `painted ${seen.join(', ')}; the earlier chat is ${earlier}`)
}

test('New chat never shows the chat whose first message waited out an outage', { skip }, () => (
  onBlankChat(async (page, blank, earlier) => {
    await page.evaluate(() => window.outage(true))
    await blank.locator('.chat__editor-content').fill(EARLIER)
    await blank.locator('.chat__send').tap()
    await blank.locator('.queued').filter({ hasText: EARLIER }).waitFor()
    await page.evaluate(() => window.outage(false))
    await page.waitForFunction(() => window.turn.running, null, { timeout: 30000 })
    await page.evaluate(() => window.turn.end())
    await settled(page)
    await assertNewChatNeverShows(page, earlier)
  })
))

for (const listed of ['as empty', 'not at all']) {
  test(`New chat never shows a just-used chat the drawer lists ${listed}`, { skip }, () => (
    onBlankChat(async (page, blank, earlier) => {
      await page.evaluate(({ id, hide }) => {
        const serve = window.fetch
        window.fetch = async (input, options = {}) => {
          const response = await serve(input, options)
          const path = new URL(String(input?.url || input), location.href).pathname
          const method = options.method || 'GET'
          // The first send is saved, but its reply never reaches the page.
          if (path === `/api/chats/${id}/messages` && method === 'POST') return new Promise(() => {})
          if (path !== '/api/chats' || method !== 'GET') return response
          const rows = await response.json()
          return Response.json(hide ? rows.filter(row => row.id !== id)
            : rows.map(row => (row.id === id ? { ...row, has_messages: false, running: false } : row)))
        }
      }, { id: earlier, hide: listed === 'not at all' })
      await blank.locator('.chat__editor-content').fill(EARLIER)
      await blank.locator('.chat__send').tap()
      await page.waitForFunction(() => window.turn.running, null, { timeout: 30000 })
      await blank.locator('.chat__msg--user').filter({ hasText: EARLIER }).waitFor()
      await page.evaluate(() => window.turn.end())
      await settled(page)
      await assertNewChatNeverShows(page, earlier)
    })
  ))
}

// Desktop Builder, entered as the keyboard path does (Shift+Enter on the logo).
async function onDesktopBuilder(run) {
  const context = await shell.browser.newContext({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${painted}[data-chat-id="pin"] [data-key="a7"]`, { timeout: 60000 })
    await settled(page)
    await page.getByRole('button', { name: 'Toggle navigation', exact: true }).focus()
    await page.keyboard.press('Shift+Enter')
    await page.waitForSelector(`${painted}[data-chat-world="builder"][data-chat-id="pin"]`, { timeout: 10000 })
    await settled(page)
    await run(page)
  } finally { await context.close() }
}

const pressNewChat = {
  phone: page => fromDrawer(page, 'New chat'),
  builder: page => page.getByRole('button', { name: 'New chat', exact: true }).first().click(),
}

const TEXT = 'Plan the herb pots'

// Presses New chat while the server refuses to create it, and types TEXT into
// that chat. Returns its id.
async function failNewChat(page, where) {
  await page.evaluate(() => {
    const serve = window.fetch
    window.fetch = (input, options = {}) => {
      const path = new URL(String(input?.url || input), location.href).pathname
      if (path === '/api/chats' && options.method === 'POST') {
        return Promise.resolve(Response.json({ detail: 'temporarily unavailable' }, { status: 503 }))
      }
      return serve(input, options)
    }
  })
  await pressNewChat[where](page)
  const blank = page.locator(`${painted}:not([data-chat-id="pin"])`)
  await blank.getByText('Couldn’t start a new chat', { exact: false }).waitFor()
  const id = await blank.getAttribute('data-chat-id')
  await blank.locator('.chat__editor-content').fill(TEXT)
  await page.waitForFunction(([id, text]) => (
    JSON.parse(sessionStorage.getItem(`draft:${id}`) || 'null')?.input === text
  ), [id, TEXT])
  assert.deepEqual(await intent(page), { chatId: id, status: 'failed' })
  return id
}

for (const [where, open] of [['phone', onPhone], ['builder', onDesktopBuilder]]) test(`a New chat that could not start keeps its id and text across a reload (${where})`, { skip }, () => (
  open(async page => {
    const id = await failNewChat(page, where)

    await page.reload()
    const restored = page.locator(`${painted}[data-chat-id="${id}"]`)
    await restored.locator('.chat__editor-content').filter({ hasText: TEXT }).waitFor({ timeout: 60000 })
    await page.waitForFunction(() => window.creates.length > 0)
    await settled(page)
    assert.deepEqual(await page.evaluate(() => window.creates), [id], 'one retry, with the same id')
    assert.deepEqual(await intent(page), { chatId: id, status: 'materialized' })
    assert.deepEqual(await page.locator(painted).evaluateAll(nodes => nodes.map(node => node.dataset.chatId)), [id])
    assert.equal(await page.evaluate(() => !!document.activeElement?.closest('.chat__editor-content')), false,
      'a reload takes no focus')
    await restored.locator('.chat__editor-content').filter({ hasText: TEXT }).waitFor()

    // Builder's New chat adds a tab once the chat exists; one screen resumes it.
    if (where === 'builder') return
    await pressNewChat[where](page)
    await settled(page)
    assert.deepEqual(await page.locator(painted).evaluateAll(nodes => nodes.map(node => node.dataset.chatId)), [id])
    assert.deepEqual(await page.evaluate(() => window.creates), [id])
  })
))

test('New chat pressed again on a chat that could not start closes the drawer over it', { skip }, () => (
  onPhone(async page => {
    const id = await failNewChat(page, 'phone')
    await fromDrawer(page, 'New chat')
    await page.locator('.drawer--open').waitFor({ state: 'detached', timeout: 5000 })
    await page.locator(`${painted}[data-chat-id="${id}"] .chat__editor-content`).filter({ hasText: TEXT }).waitFor()
  })
))

const leave = {
  'left before the reload': async page => {
    await fromDrawer(page, 'Garden plan')
    await page.waitForSelector(`${painted}[data-chat-id="pin"]`)
    await page.reload()
  },
  'replaced by a link': page => page.goto(`${shell.origin}/shell/?chat=pin`),
}
for (const [how, go] of Object.entries(leave)) test(`a New chat that could not start waits for the next New chat when ${how}`, { skip }, () => (
  onPhone(async page => {
    const id = await failNewChat(page, 'phone')
    await go(page)
    await page.waitForSelector(`${painted}[data-chat-id="pin"] [data-key="a7"]`, { timeout: 60000 })
    await settled(page)
    assert.deepEqual(await page.evaluate(() => window.creates), [], 'nothing asks for a chat that is not open')
    await fromDrawer(page, 'New chat')
    await page.locator(`${painted}[data-chat-id="${id}"] .chat__editor-content`).filter({ hasText: TEXT }).waitFor()
    await settled(page)
    assert.deepEqual(await page.evaluate(() => window.creates), [id])
  })
))

test('a created New chat that is gone after a reload is still removed', { skip }, () => (
  onBlankChat(async (page, _blank, id) => {
    await page.waitForFunction(id => (
      JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status === 'materialized'
        && JSON.parse(sessionStorage.getItem('new-chat-intent'))?.chatId === id
    ), id)
    // The fake backend forgets the chat, as if it was deleted meanwhile.
    await page.reload()
    await page.waitForFunction(([selector, gone]) => {
      const shown = document.querySelector(selector)?.dataset.chatId
      return shown && shown !== gone
    }, [painted, id], { timeout: 60000 })
    await settled(page)
    assert.ok(!(await page.evaluate(() => window.creates)).includes(id), 'the deleted id is not recreated')
  })
))
