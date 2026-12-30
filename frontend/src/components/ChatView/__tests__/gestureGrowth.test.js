// A gesture costs the same in a long chat as in a short one. What made Möbius
// lag as chats grew was rarely the gesture's own work: a style rule or an
// attribute somewhere made the browser restyle every message each time. This
// counts what is restyled, in the real App in Chromium over an in-page fake
// backend (builderSwitchPin.fixture.jsx), and compares two lengths; ARCHITECTURE.md
// ("A gesture must not cost more") says which rules do it.
// backend/tests/test_drawer_chat_list_growth.py does the same for the chat list.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { restyledBy } from '../../../lib/__tests__/restyled.mjs'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'the mounted gesture growth test')
const { skip } = shell
const CHAT = '[data-chat-surface="painted"][data-chat-id="pin"]'

const menu = page => page.locator(CHAT).getByRole('button', { name: /^Chat options/ }).click()
const editor = page => page.locator(`${CHAT} .chat__editor-content`)
const scrollBy = distance => page => page.locator(`${CHAT} .chat__scroll`).evaluate((node, by) => node.scrollBy(0, by), distance)

// What opens, and how; Escape closes each.
const OPENS = {
  'the chat menu': ['.composer-popover', menu],
  'the drawer': ['.drawer--open', page => page.getByRole('button', { name: 'Toggle navigation' }).click()],
  search: ['.global-search', page => page.keyboard.press('Control+k')],
  'a panel': ['.chat-summary__title', async page => {
    await menu(page)
    await page.getByRole('button', { name: 'Chat summary' }).click()
  }],
}
const GESTURES = {
  ...Object.fromEntries(Object.entries(OPENS).flatMap(([name, [shown, open]]) => [
    [`open ${name}`, async page => { await open(page); await page.locator(shown).first().waitFor() }],
    [`close ${name}`, async page => { await page.keyboard.press('Escape'); await page.locator(shown).first().waitFor({ state: 'hidden' }) }],
  ])),
  'start typing': page => editor(page).pressSequentially('A'),
  'type on': page => editor(page).pressSequentially('nother bed'),
  'clear the message': page => editor(page).fill(''),
  'scroll up': scrollBy(-300),
  'scroll down': scrollBy(300),
}

async function costs(exchanges) {
  const context = await shell.browser.newContext({ viewport: { width: 412, height: 915 }, isMobile: true, hasTouch: true })
  try {
    await context.addInitScript(count => { window.pinExchanges = count }, exchanges)
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.locator(`${CHAT} [data-key="a${exchanges - 1}"]`).waitFor({ timeout: 60000 })
    // The page's own styles, which main.jsx loads and the fixture does not.
    await page.addStyleTag({ url: '/src/index.css?direct' })
    await settled(page)
    const cost = {}
    // The second round is measured: the first loads each gesture's own code.
    for (const round of [1, 2]) for (const [name, act] of Object.entries(GESTURES)) {
      cost[name] = await restyledBy(page, async () => {
        await act(page)
        await settled(page)
      })
    }
    return cost
  } finally { await context.close() }
}

test('a gesture restyles as little in a long chat as in a short one', { skip }, async () => {
  const [short, long] = [await costs(5), await costs(100)]
  if (process.env.QA_COSTS) console.error(JSON.stringify({ short, long }))
  // Anything done per message is done at least once for each exchange.
  const grew = Object.keys(GESTURES).filter(name => long[name] - short[name] >= 100 - 5)
    .map(name => `${name}: ${short[name]} elements with 5 exchanges, ${long[name]} with 100`)
  assert.deepEqual(grew, [])
})
