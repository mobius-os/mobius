// The first message of a new chat can outlive a connection outage: it is kept on
// the device and sent later. That chat is then used, so the next New chat must
// open a fresh one and never show the earlier conversation on the way. Nor may it
// when the first send's reply is still outstanding and the drawer list does not
// show the chat as used yet. The real App runs in Chromium over an in-page fake
// backend (builderSwitchPin.fixture.jsx).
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

// Opens a phone page on `pin`, then presses New chat. `run` gets the page, the
// blank chat now showing and its id.
async function onBlankChat(run) {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${painted}[data-chat-id="pin"] [data-key="a7"]`, { timeout: 60000 })
    await settled(page)
    await fromDrawer(page, 'New chat')
    const blank = page.locator(`${painted}:not([data-chat-id="pin"])`)
    await blank.locator('.chat__editor-content').waitFor()
    await settled(page)
    await run(page, blank, await blank.getAttribute('data-chat-id'))
  } finally { await context.close() }
}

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
