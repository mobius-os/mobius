// A chat is reopened on a slow server and scrolled up at once: the page asks
// for its older messages, then a fresh read moves where the loaded part
// starts, and only then do the older messages arrive. They used to be stacked
// on rows already there, and each redraw left one more copy of the owner's
// message on the page. Every message shows once, whatever arrives first.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'older page')
const chat = '[data-chat-surface="painted"][data-chat-id="pin"]'

const open = (page, title) => page.evaluate(name => {
  const row = [...document.querySelectorAll('.drawer *, nav *, aside *')].find(node => !node.children.length && node.textContent === name)
  row.dispatchEvent(new MouseEvent('click', { bubbles: true }))
}, title)
const wheel = async (page, by, times = 1) => {
  await page.mouse.move(900, 400)
  for (let i = 0; i < times; i += 1) { await page.mouse.wheel(0, by); await page.waitForTimeout(40) }
}
// Each owner message on the page, with how many times it is drawn.
const drawn = page => page.evaluate(sel => {
  const counts = {}
  for (const row of document.querySelectorAll(`${sel} .chat__list > [data-cid]`)) counts[row.dataset.cid] = (counts[row.dataset.cid] || 0) + 1
  return counts
}, chat)

async function opened(setup) {
  const context = await shell.browser.newContext({ viewport: { width: 1440, height: 900 } })
  const page = await context.newPage()
  const asked = []
  await page.exposeFunction('askedFor', search => { asked.push(search) })
  await page.addInitScript(values => {
    Object.assign(window, { paged: true, olderLatency: 6000 }, values)
    // The fixture installs its backend as window.fetch; what the page asks of
    // it is noted on the way.
    let backend = window.fetch
    Object.defineProperty(window, 'fetch', {
      configurable: true, set(next) { backend = next },
      get: () => (input, options) => {
        const url = new URL(String(input?.url || input), location.href)
        if (/\/chats\/pin$/.test(url.pathname)) window.askedFor(url.search)
        return backend(input, options)
      },
    })
  }, setup)
  await page.goto(`${shell.origin}/shell/?chat=pin`)
  await page.waitForSelector(`${chat} [data-key="a${setup.pinExchanges - 1}"]`, { timeout: 60000 })
  await settled(page)
  return { context, page, asked }
}

async function everyMessageOnce(page, asked) {
  for (let i = 0; i < 10; i += 1) { await page.waitForTimeout(1000); await wheel(page, -4) }
  const counts = await drawn(page)
  assert.ok(asked.some(search => search.includes('before=')), `older messages were asked for: ${asked}`)
  assert.deepEqual(Object.entries(counts).filter(([, times]) => times > 1), [])
  return counts
}

test('every message shows once: a long chat reopened at its first loaded message', { skip: shell.skip, timeout: 120000 }, async () => {
  // The saved place is the first loaded row, so the fresh read starts one row
  // above it. The helper's hidden result makes that row above the owner's.
  const { context, page, asked } = await opened({ pinExchanges: 24, pinHelper: 6, olderLatency: 60000 })
  try {
    await wheel(page, -900, 14)
    await wheel(page, 1)
    await page.waitForTimeout(900)
    await open(page, 'Reading list')
    await page.waitForTimeout(700)
    await page.evaluate(() => { window.turn.elsewhere(); Object.assign(window, { readLatency: 1200, olderLatency: 6000 }) })
    asked.length = 0
    await open(page, 'Garden plan')
    await page.waitForTimeout(400)
    await wheel(page, -4, 8)
    await everyMessageOnce(page, asked)
  } finally {
    await context.close()
  }
})

test('every message shows once: a short chat opened part-way, then read again whole', { skip: shell.skip, timeout: 120000 }, async () => {
  // With no saved copy the chat opens around the saved place; its next read
  // brings the whole chat, which fits one page.
  const { context, page, asked } = await opened({ pinExchanges: 9 })
  try {
    await wheel(page, -900, 14)
    await wheel(page, 700)
    await page.waitForTimeout(900)
    await page.evaluate(async () => {
      for (const { name } of await indexedDB.databases()) indexedDB.deleteDatabase(name)
    })
    asked.length = 0
    await page.reload()
    await page.waitForSelector(`${chat} [data-cid]`, { timeout: 60000 })
    await page.waitForTimeout(600)
    await wheel(page, -4, 8)
    await page.evaluate(() => { window.turn.elsewhere(); window.turn.changed() })
    await everyMessageOnce(page, asked)
  } finally {
    await context.close()
  }
})
