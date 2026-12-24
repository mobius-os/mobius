// New chat in a project, pressed as in the Möbius sidebar by its owner and by
// both kinds of members, in Chromium (projectNewChats.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectNewChats.fixture.jsx')
const DESKTOP = { viewport: { width: 1100, height: 700 } }

const newChat = page => page.locator('.drawer__item--new')
const tabs = page => page.locator('.project-tabs__strip [role="tab"]')
const chats = page => page.locator('.test-chat')

// Every press is taken at once: another tab in front, the row never renamed or
// switched off while the server has yet to answer any of them.
async function pressThreeTimes(page, already = 0) {
  for (let pressed = 1; pressed <= 3; pressed += 1) {
    await newChat(page).click()
    assert.equal(await tabs(page).count(), already + pressed)
    assert.equal((await newChat(page).textContent()).trim(), 'New chat')
    assert.equal(await newChat(page).isEnabled(), true)
    assert.equal(await tabs(page).last().getAttribute('aria-selected'), 'true')
  }
  assert.equal(await page.getByText(/Creating|Starting/).count(), 0)
}

test('the owner opens as many new chats as they press for, before any exists', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await pressThreeTimes(page)
  const opened = await chats(page).evaluateAll(nodes => nodes.map(node => node.dataset.id))
  assert.deepEqual(await page.evaluate(() => window.server.focused), opened, 'each took the cursor')
  assert.deepEqual(await page.evaluate(() => window.server.chats), [])
  await page.evaluate(() => window.release())
  await page.waitForFunction(() => document.querySelectorAll('.test-chat[data-state="ready"]').length === 3)
  assert.equal(await tabs(page).count(), 3, 'they stay open once they exist')
  assert.deepEqual((await page.evaluate(() => window.server.chats.map(chat => chat.id))).sort(), opened.sort())
})

test('New chat comes back to the blank left in a closed tab, but not to one used elsewhere', { skip }, async () => {
  const page = await open({}, DESKTOP)
  const ready = () => page.waitForFunction(() => document.querySelector('.test-chat')?.dataset.state === 'ready')
  const idInFront = () => chats(page).first().getAttribute('data-id')
  await newChat(page).click()
  await ready()
  const blank = await idInFront()
  await tabs(page).first().press('Delete')
  await tabs(page).first().waitFor({ state: 'detached' })
  await newChat(page).click()
  await ready()
  assert.equal(await idInFront(), blank)
  await tabs(page).first().press('Delete')
  await tabs(page).first().waitFor({ state: 'detached' })
  // Another browser wrote in it, which this page has not heard.
  await page.evaluate(() => { window.server.chats[0] = { ...window.server.chats[0], has_messages: true } })
  await newChat(page).click()
  await page.waitForFunction(used => { const chat = document.querySelector('.test-chat'); return chat?.dataset.state === 'ready' && chat.dataset.id !== used }, blank)
  assert.equal(await tabs(page).count(), 1)
})

test('a message sent before the chat exists goes out once it does, and a failed start can be retried', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  await page.getByRole('button', { name: 'Send early' }).click()
  await page.evaluate(() => { window.refuse = 503; window.release() })
  await page.locator('.test-chat[data-state="error"]').waitFor()
  assert.deepEqual(await page.evaluate(() => window.server.sent), [])
  await page.getByRole('button', { name: 'Retry' }).click()
  await page.evaluate(() => { window.refuse = 0; window.release() })
  await page.waitForFunction(() => window.server.sent.length === 1)
  assert.deepEqual(await page.evaluate(() => window.server.sent), [[await chats(page).first().getAttribute('data-id'), 'Plan the beds']])
})

test('sending in a chat that could not be created tries again, as in the Möbius sidebar', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  await page.evaluate(() => { window.refuse = 503; window.release() })
  await page.locator('.test-chat[data-state="error"]').waitFor()
  await page.evaluate(() => { window.refuse = 0 })
  await page.getByRole('button', { name: 'Send early' }).click()
  await page.locator('.test-chat[data-state="creating"]').waitFor()
  await page.evaluate(() => window.release())
  await page.waitForFunction(() => window.server.sent.length === 1)
})

for (const as of ['link', 'handle']) {
  test(`a member (${as}) opens as many new chats as they press for`, { skip }, async () => {
    const page = await open({ as, hold: 1 }, DESKTOP)
    await newChat(page).waitFor()
    await pressThreeTimes(page)
    assert.equal(await page.getByText("What's on your mind?").last().isVisible(), true)
    // Typed before the chat is there: the space must not press New chat again.
    await page.keyboard.type('a b c')
    assert.equal(await tabs(page).count(), 3)
    await page.evaluate(() => window.release())
    await page.waitForFunction(() => window.server.chats.length === 3)
    await page.locator('.project-tabs__panel:not([hidden]) iframe').waitFor({ state: 'attached' })
    assert.equal(await tabs(page).count(), 3)
  })
}

test('a member on an owner’s Möbius that keeps to one blank chat lands in that one', { skip }, async () => {
  const page = await open({ as: 'handle', old: 1 }, DESKTOP)
  await newChat(page).waitFor()
  await newChat(page).click()
  await newChat(page).click()
  await page.waitForFunction(() => window.server.created.length >= 2 && document.querySelectorAll('.project-tabs__strip [role="tab"]').length === 1)
  await page.locator('iframe').waitFor({ state: 'attached' })
})
