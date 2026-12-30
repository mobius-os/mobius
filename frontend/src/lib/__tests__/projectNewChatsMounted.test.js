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
const inFront = page => page.locator('.test-chat[data-active="true"]')
async function send(page, text = 'Plan the beds') {
  await inFront(page).locator('[contenteditable="true"]').fill(text)
  await page.keyboard.press('Enter')
}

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

test('/new typed before the chat exists asks for a chat in its project', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  await send(page, '/new Plan the beds')
  await page.waitForFunction(() => window.server.commands.length === 1)
  assert.deepEqual(await page.evaluate(() => window.server.commands), [{ projectId: 'garden', settings: null, firstMessage: 'Plan the beds' }])
  assert.deepEqual(await page.evaluate(() => window.server.sent), [])
})

test('a message sent before the chat exists goes out once it does, and a failed start can be retried', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  await send(page)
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
  await send(page)
  await page.locator('.test-chat[data-state="creating"]').waitFor()
  await page.evaluate(() => window.release())
  await page.waitForFunction(() => window.server.sent.length === 1)
})

test('a message sent before its chat exists says so once its tab is behind, and goes out when it is in front', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  const first = await chats(page).first().getAttribute('data-id')
  await send(page)
  await newChat(page).click()
  await page.evaluate(() => window.release())
  await page.waitForFunction(() => window.server.chats.length === 2)
  assert.equal((await tabs(page).first().textContent()).trim(), 'Not sent yet')
  assert.deepEqual(await page.evaluate(() => window.server.sent), [])
  await tabs(page).first().click()
  await page.waitForFunction(() => window.server.sent.length === 1)
  assert.deepEqual(await page.evaluate(() => window.server.sent), [[first, 'Plan the beds']])
  await tabs(page).last().click()
  assert.equal((await tabs(page).first().textContent()).trim(), 'New chat')
})

test('a message waits, and says so, until its chat has loaded, whatever another chat sends meanwhile', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  const sent = () => page.evaluate(() => window.server.sent)
  const label = async () => (await tabs(page).first().textContent()).trim()
  await newChat(page).click()
  const first = await inFront(page).getAttribute('data-id')
  await send(page, 'Plan the beds')
  await newChat(page).click()
  await page.evaluate(() => { window.holdChats = true; window.release() })
  await page.waitForFunction(() => window.server.chats.length === 2)
  // In front again, but left while it loads, and another message is sent early.
  await tabs(page).first().click()
  await page.waitForFunction(() => window.loadingChats() > 0)
  await newChat(page).click()
  const other = await inFront(page).getAttribute('data-id')
  assert.equal(await label(), 'Not sent yet')
  await send(page, 'Order the seeds')
  await page.evaluate(() => { window.loadChats(); window.release() })
  await page.waitForFunction(() => window.server.sent.length === 1)
  assert.deepEqual(await sent(), [[other, 'Order the seeds']])
  assert.equal(await label(), 'Not sent yet')
  await tabs(page).first().click()
  await page.waitForFunction(() => window.server.sent.length === 2)
  for (const tab of [tabs(page).last(), tabs(page).first(), tabs(page).last()]) await tab.click()
  await page.waitForTimeout(300)
  assert.deepEqual(await sent(), [[other, 'Order the seeds'], [first, 'Plan the beds']], 'each once')
  assert.equal(await label(), 'New chat')
})

test('a message still waiting for its chat to load goes out once after a reload', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  const first = await inFront(page).getAttribute('data-id')
  await send(page)
  await newChat(page).click()
  await page.evaluate(() => { window.holdChats = true; window.release() })
  await page.waitForFunction(() => window.server.chats.length === 2)
  await tabs(page).first().click()
  await page.waitForFunction(() => window.loadingChats() > 0)
  await page.addInitScript(rows => { window.startWith = rows }, await page.evaluate(() => window.server.chats))
  await page.reload()
  await page.waitForFunction(() => window.server?.sent.length === 1)
  await page.waitForTimeout(300)
  assert.deepEqual(await page.evaluate(() => window.server.sent), [[first, 'Plan the beds']])
})

test('a message sent early is kept when the project is left before its chat exists', { skip }, async () => {
  const page = await open({ hold: 1 }, DESKTOP)
  await newChat(page).click()
  const chat = await chats(page).first().getAttribute('data-id')
  await send(page)
  await page.evaluate(() => window.leave())
  await page.evaluate(() => window.release())
  await page.waitForFunction(() => window.server.chats.length === 1)
  assert.deepEqual(await page.evaluate(() => window.server.sent), [])
  await page.evaluate(() => window.enter())
  await page.waitForFunction(() => { window.release(); return window.server.sent.length === 1 })
  assert.deepEqual(await page.evaluate(() => [window.server.sent, window.server.chats.length]), [[[chat, 'Plan the beds']], 1])
})

test('a chat that could not be created is still there, and can be retried, after a reload', { skip }, async () => {
  const page = await open({}, DESKTOP)
  await page.addInitScript(() => { window.refuse = 503 })
  await page.evaluate(() => { window.refuse = 503 })
  await newChat(page).click()
  const chat = await chats(page).first().getAttribute('data-id')
  await page.locator('.test-chat[data-state="error"]').waitFor()
  await page.reload()
  await page.locator('.test-chat[data-state="error"]').waitFor()
  assert.equal(await tabs(page).count(), 1)
  assert.equal(await chats(page).first().getAttribute('data-id'), chat, 'what was typed is kept under this id')
  await page.evaluate(() => { window.refuse = 0 })
  await page.getByRole('button', { name: 'Retry' }).click()
  await page.locator('.test-chat[data-state="ready"]').waitFor()
  assert.deepEqual(await page.evaluate(() => window.server.chats.map(row => row.id)), [chat])
})

const PHONE = { viewport: { width: 390, height: 844 } }
const rows = page => page.locator('.project-chat-row')
const showList = page => page.getByRole('button', { name: 'Back to Garden plan' }).click()

for (const as of ['owner', 'link', 'handle']) {
  test(`on a phone, New chat comes back to the blank left open, and the list leaves it out (${as})`, { skip }, async () => {
    const page = await open({ as, hold: 1 }, PHONE)
    // A member's page asks for each chat as it is created.
    const made = () => page.evaluate(() => window.server.chats.length)
    await showList(page)
    for (let pressed = 1; pressed <= 3; pressed += 1) {
      await newChat(page).click()
      if (as === 'owner' && pressed === 1) await inFront(page).locator('[contenteditable="true"]').fill('Plan the')
      await showList(page)
      assert.equal(await rows(page).count(), 0, 'before it exists')
    }
    await page.evaluate(() => window.release())
    await page.waitForFunction(() => window.server.chats.length === 1)
    for (let pressed = 1; pressed <= 2; pressed += 1) {
      await newChat(page).click()
      if (as === 'owner') {
        assert.equal(await chats(page).count(), 1)
        assert.equal((await inFront(page).locator('[contenteditable="true"]').textContent()).trim(), 'Plan the')
      }
      await showList(page)
      assert.equal(await rows(page).count(), 0, 'once it exists')
    }
    await page.waitForTimeout(300)
    assert.equal(await made(), 1)
  })
}

test('on a phone, a new chat with a message still to be sent is in the list', { skip }, async () => {
  const page = await open({ hold: 1 }, PHONE)
  await showList(page)
  await newChat(page).click()
  const waiting = await inFront(page).getAttribute('data-id')
  await send(page)
  await showList(page)
  await newChat(page).click()
  assert.notEqual(await inFront(page).getAttribute('data-id'), waiting, 'New chat leaves it alone')
  await page.evaluate(() => window.release())
  await page.waitForFunction(() => window.server.chats.length === 2)
  await showList(page)
  assert.equal(await rows(page).count(), 1)
  assert.match(await rows(page).textContent(), /Not sent yet/)
  assert.equal(await rows(page).getAttribute('data-chat-id'), waiting)
})

for (const action of ['Delete', 'Remove from project']) {
  test(`on a phone, a chat whose message still waits leaves the list for good (${action})`, { skip }, async () => {
    const page = await open({ hold: 1 }, PHONE)
    await showList(page)
    await newChat(page).click()
    const waiting = await inFront(page).getAttribute('data-id')
    await send(page)
    await showList(page)
    await newChat(page).click()
    await page.evaluate(() => window.release())
    await page.waitForFunction(() => window.server.chats.length === 2)
    await showList(page)
    assert.match(await rows(page).textContent(), /Not sent yet/)
    await rows(page).focus()
    await page.keyboard.press('Shift+F10')
    await page.getByRole('menuitem', { name: action, exact: true }).click()
    await page.waitForFunction(() => window.server.chats.length === 1)
    await rows(page).waitFor({ state: 'detached' })
    assert.deepEqual(await page.evaluate(() => window.server.sent), [])
    assert.match(await page.evaluate(id => sessionStorage.getItem(`draft:${id}`), waiting), /Plan the beds/, 'a chat that only left the project still has the text')
    await page.reload()
    await newChat(page).waitFor()
    await page.waitForTimeout(300)
    assert.equal(await rows(page).count(), 0)
  })
}

for (const as of ['link', 'handle']) {
  test(`a member's restored tabs stay open when New chat is pressed before the list has loaded (${as})`, { skip }, async () => {
    const page = await open({ as }, DESKTOP)
    const key = `mobius:project-open:member:${as === 'handle' ? 'remote-garden' : 'garden'}`
    await page.addInitScript(key => {
      window.startWith = ['a', 'b'].map(id => ({ id, title: `Chat ${id}`, mine: true, author: 'Sam', shared: false, has_messages: true, title_locked: false }))
      window.holdList = true
      sessionStorage.setItem(key, JSON.stringify({ tabs: ['chat:a', 'chat:b'], activeTab: 'chat:b' }))
    }, key)
    await page.reload()
    await newChat(page).click()
    await page.waitForFunction(() => window.server.chats.length === 3)
    await page.waitForTimeout(300)
    assert.equal(await tabs(page).count(), 3)
    await page.evaluate(() => window.releaseList())
    await page.getByRole('tab', { name: 'Chat a' }).waitFor()
    assert.equal(await tabs(page).count(), 3)
  })

  test(`a member's (${as}) open chat stays while the owner's Möbius is out of reach`, { skip }, async () => {
    const page = await open({ as }, DESKTOP)
    // Saved as the reloaded page starts: a page still opening, with nothing in
    // front yet, forgets the tabs saved for it.
    await page.addInitScript(key => {
      sessionStorage.setItem(key, JSON.stringify({ tabs: ['chat:a'], activeTab: 'chat:a' }))
      window.startWith = [{ id: 'a', title: 'Chat a', mine: true, author: 'Sam', shared: false, has_messages: true, title_locked: false }]
    }, `mobius:project-open:member:${as === 'handle' ? 'remote-garden' : 'garden'}`)
    await page.reload()
    const frame = page.locator('.project-tabs__panel:not([hidden]) iframe')
    await frame.waitFor({ state: 'attached' })
    // What was typed or just sent is only in this frame: another one, even of
    // the same chat, would open without it.
    await frame.evaluate(node => { node.dataset.kept = 'yes' })
    await page.evaluate(() => { window.unreachable = true; return window.refresh() })
    assert.equal(await page.locator('iframe[data-kept="yes"]').count(), 1)
    await page.evaluate(() => { window.unreachable = false; return window.refresh() })
    assert.equal(await page.locator('iframe[data-kept="yes"]').count(), 1)
  })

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
    assert.equal(await rows(page).count(), 0, 'blanks are tabs, never in the list')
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
