/**
 * What an app adds to Möbius's screens (building-apps.md "Adding to Möbius's
 * screens"), through the real apply, page and frame: only the chat transcript
 * is mocked.
 *
 * Run: scripts/playwright-local.sh --allow-local-e2e tests/app-extras.spec.mjs
 */
import { readFileSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { applyApp } from './app-source.mjs'
import { runtimeSnapshot } from './_chatTestPrerequisites.mjs'
import { attachCleanup } from './_chatTracker.mjs'
import { disconnectDelivery } from './_connectivity.mjs'
import { mountReplyFooter } from './_replyFooterFixture.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
const CHAT_ID = '70000000-0000-4000-8000-00000000e1a5'
const SLUG = 'e2e-extras'
const read = name => readFileSync(new URL(`./fixtures/app-extras/${name}`, import.meta.url), 'utf8')
const block = label => '```mobius-app\n' + JSON.stringify({
  app: SLUG, interaction: 'view', intent: `show:${label.toLowerCase()}`, title: `View ${label}`, component: 'given', data: { label },
}) + '\n```'

test.use({ serviceWorkers: 'block', viewport: { width: 390, height: 844 } })

attachCleanup()

let token
const install = (request, manifest, capabilities = {}) => applyApp(request, token, {
  slug: SLUG, name: 'Extras fixture', jsxSource: read('index.jsx'),
  capabilities: { 'chat.blocks.passive': { version: 1 }, ...capabilities },
  manifest: { source_files: ['ui/composer.jsx', 'ui/start.jsx', 'ui/reply.jsx'], ...manifest },
  files: Object.fromEntries(['ui/composer.jsx', 'ui/start.jsx', 'ui/reply.jsx'].map(name => [name, read(name)])),
})

const everything = JSON.parse(read('contributes.json'))
// A drawing goes over Möbius's own start screen here, not the app's.
const drawing = { ...everything, parts: [] }

async function setUp(page, request, { capabilities, contributes = everything } = {}) {
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  token = await page.evaluate(() => localStorage.getItem('token'))
  const { app } = await install(request, { contributes }, capabilities)
  expect(app.contributes.parts.map(entry => entry.part)).toEqual(contributes.parts.map(entry => entry.part))
  return `${app.id}:${app.contributes.page_version}`
}

// What it adds shows in every chat, so it is taken back for the tests after these.
test.afterEach(async ({ request }) => {
  const { app } = await install(request, {})
  expect(app.contributes).toBeNull()
})

async function openChat(page, assistant, query = '', state = {}) {
  await page.route(/\/api\/chats(?:\?.*)?$/, route => route.request().method() !== 'GET' ? route.fallback()
    : route.fulfill({ json: [{
      id: CHAT_ID, title: 'Extras', created_at: '2026-10-23T00:00:00Z', updated_at: '2026-10-23T00:00:00Z',
      activity_at: '2026-10-23T00:00:00Z', pinned_at: null, created_by_app_id: null, has_messages: true, running: false,
    }] }))
  await page.route(new RegExp(`/api/chats/${CHAT_ID}(?:\\?.*)?$`), route => route.request().method() !== 'GET' ? route.fallback()
    : route.fulfill({ json: {
      messages: assistant.flatMap((content, index) => [
        { id: `u${index}`, role: 'user', content: `Question ${index}`, ts: 1700000000000 + index * 2, blocks: [] },
        { id: `a${index}`, role: 'assistant', content, ts: 1700000000001 + index * 2, blocks: [] },
      ]),
      total: assistant.length * 2, offset: 0, ...runtimeSnapshot(), ...state,
    } }))
  await page.route(/\/api\/chats\/[0-9a-f-]+\/stream$/, route => route.fulfill({ status: 204, body: '' }))
  await page.goto(`${BASE}/shell/?chat=${CHAT_ID}${query}`, { waitUntil: 'domcontentloaded' })
  const chat = page.locator('[data-chat-surface="painted"]')
  await expect(chat.locator('.chat__reply:not(.chat__reply--foot)')).toHaveCount(assistant.length)
  return chat
}

const lines = count => Array.from({ length: count }, (_, i) => `Line ${i}.`).join('\n\n')
const payload = async frame => JSON.parse(await frame.locator('#payload').innerText())

test('an app adds buttons to a reply and the message box, each opening its component', async ({ page, request }) => {
  await setUp(page, request)
  const chat = await openChat(page, ['Rest the dough.', 'Here.\n\n**The end.**'])
  const reply = chat.locator('.chat__reply').last()

  // Under a reply, with the reply's words.
  await reply.getByText('The end.').click()
  await reply.getByRole('button', { name: 'More for this reply' }).click()
  await page.getByRole('menuitem', { name: 'Keep this' }).click()
  const opened = reply.locator('.app-extras-reply').frameLocator('iframe')
  expect(await payload(opened)).toEqual({ component: 'given', place: 'message', data: { action: 'keep', item: {
    kind: 'message', chatId: CHAT_ID, messageId: 'a1', text: expect.stringMatching(/^Here\.\s+The end\.$/), markdown: 'Here.\n\n**The end.**' } } })
  await opened.getByRole('button', { name: 'Done' }).click()
  await expect(reply.locator('.app-extras-reply')).toHaveCount(0)

  // From the message box: its text goes into the draft and is not sent.
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await box.click()
  await page.keyboard.type('/ke')
  // The Brain menu goes on with the command being typed.
  await page.getByRole('button', { name: 'Chat options' }).click()
  await page.getByText('Slash commands').click()
  await expect(page.getByRole('option')).toHaveText([/Keep this/])
  await page.keyboard.press('Enter')
  const sheet = page.getByRole('dialog', { name: 'Keep this' })
  await sheet.frameLocator('iframe').getByRole('button', { name: 'Done' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(box).toHaveText('from the app')
  await expect(chat.locator('.chat__reply')).toHaveCount(2)
})

test('one that is in use as soon as it opens closes the one before it', async ({ page, request }) => {
  await setUp(page, request)
  const chat = await openChat(page, ['First.', 'Second.'])
  const play = async index => {
    const reply = chat.locator('.chat__reply').nth(index)
    await reply.locator('p').first().click()
    await reply.getByRole('button', { name: 'More for this reply' }).click()
    await page.getByRole('menuitem', { name: 'Play this' }).click()
    await expect(reply.locator('.app-extras-reply').frameLocator('iframe').getByRole('button', { name: 'Stop' })).toBeVisible()
    return reply
  }
  const first = await play(0)
  const second = await play(1)
  await expect(first.locator('.app-extras-reply')).toHaveCount(0)
  await expect(second.getByRole('button', { name: 'More for this reply' })).toBeFocused()
  const frame = await second.locator('.app-extras-reply iframe').elementHandle()
  await page.waitForTimeout(1500)
  expect(await frame.evaluate(node => node.isConnected), 'the second one never started over').toBe(true)
})

test('the apps’ button and References share the footer’s one line', async ({ page, request }) => {
  await setUp(page, request)
  await page.setViewportSize({ width: 320, height: 844 })
  const { replies } = await mountReplyFooter(page, BASE, { sources: [{ url: 'https://example.com/docs', title: 'Docs' }] })
  const footer = replies.last().locator('.chat__msg-meta--start')
  const more = await footer.getByRole('button', { name: 'More for this reply' }).boundingBox()
  const references = await footer.getByRole('button', { name: 'References 1' }).boundingBox()
  expect(Math.abs(more.y + more.height / 2 - references.y - references.height / 2)).toBeLessThan(1)
  expect(more.x + more.width).toBeLessThanOrEqual(references.x)
  expect(references.x + references.width).toBeLessThanOrEqual(320)
})

test('the “…” menu fits a phone and stays while it is open', async ({ page, request }) => {
  await setUp(page, request)
  await page.setViewportSize({ width: 360, height: 780 })
  const chat = await openChat(page, ['Here.'])
  const reply = chat.locator('.chat__reply')
  const footer = chat.locator('.chat__msg-meta--start')
  await reply.getByText('Here.').click()
  await reply.getByRole('button', { name: 'More for this reply' }).click()
  await page.mouse.move(2, 2)
  await expect(page.getByRole('menuitem', { name: 'Put this whole answer on my reading list' })).toBeInViewport({ ratio: 1 })
  await expect(footer, 'the tap that showed the footer has run out').not.toHaveClass(/chat__msg-meta--visible/, { timeout: 7000 })
  await expect(footer).toHaveCSS('opacity', '1')
  await expect(page.getByRole('menuitem', { name: 'Keep this' })).toBeFocused()
  for (let i = 0; i < 3; i += 1) await page.keyboard.press('Tab')
  await expect(page.getByRole('menuitem'), 'tabbing out closes it').toHaveCount(0)
  await reply.getByText('Here.').click()
  await reply.getByRole('button', { name: 'More for this reply' }).click()
  await page.getByRole('menuitem', { name: 'Keep this' }).click()
  await expect(reply.locator('.app-extras-reply iframe')).toHaveCount(1)
})

test('a press in the “…” menu counts in Safari, which focuses what is around a pressed button', async ({ page, request }) => {
  await setUp(page, request)
  // Chrome and WebKit on Linux focus the button itself, so its rule is copied.
  await page.addInitScript(() => document.addEventListener('mousedown', event => {
    const button = event.target.closest?.('button')
    if (!button || event.defaultPrevented) return
    event.preventDefault()
    const around = button.parentElement.closest('[tabindex]')
    if (around) around.focus()
    else document.activeElement.blur()
  }))
  const chat = await openChat(page, ['Here.'])
  const reply = chat.locator('.chat__reply')
  const more = reply.getByRole('button', { name: 'More for this reply' })
  await reply.getByText('Here.').click()
  await more.click()
  await expect(page.getByRole('menuitem', { name: 'Keep this' })).toBeFocused()
  await more.click()
  await expect(page.getByRole('menuitem'), 'pressing “…” again closes it').toHaveCount(0)
  await more.click()
  await page.getByRole('menuitem', { name: 'Keep this' }).click()
  await expect(reply.locator('.app-extras-reply iframe')).toHaveCount(1)
})

test('a window opened from the sidebar closes when its component opens something', async ({ page, request }) => {
  await setUp(page, request)
  await page.setViewportSize({ width: 1280, height: 800 })
  await openChat(page, ['Here.'])
  await page.getByRole('button', { name: 'Extras', exact: true }).click({ button: 'right' })
  await page.getByRole('menuitem', { name: 'Keep this' }).click()
  const sheet = page.getByRole('dialog', { name: 'Keep this' })
  const inside = sheet.frameLocator('iframe')
  await expect(inside.locator('#payload')).toBeVisible()
  await sheet.getByRole('button', { name: 'Close' }).focus()
  await page.keyboard.press('Tab')
  await expect(inside.getByRole('button', { name: 'More 0' })).toBeFocused()
  await inside.getByRole('button', { name: 'Open app' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(page.frameLocator('iframe').getByText('Open', { exact: true })).toBeVisible()
})

test('an app’s reply is drawn once when open questions sit between the answer and its footer', async ({ page, request }) => {
  await setUp(page, request, { contributes: { parts: [{ part: 'reply', file: 'ui/reply.jsx' }] } })
  const chat = await openChat(page, ['Here.'], '', { owner_block_run_id: 'a0', owner_requests_version: 1, owner_requests: [
    { id: 'r1', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] },
  ] })
  await expect(chat.getByText('How formal?')).toBeVisible()
  await expect(chat.locator('.chat__reply--foot'), 'the footer is below the question').toHaveCount(1)
  await expect(chat.locator('.fixture-reply')).toHaveCount(1)
})

test('opening a component moves the chat only as far as showing it takes, and scrolling away keeps it', async ({ page, request }) => {
  await setUp(page, request)
  const chat = await openChat(page, ['First.', 'Second.', lines(80)])
  const scrolled = () => chat.locator('.chat__scroll').evaluate(node => node.scrollTop)
  await page.mouse.move(195, 400)
  await page.mouse.wheel(0, -5000)
  await expect.poll(scrolled).toBe(0)
  await page.waitForTimeout(400) // the chat's own settle after a scroll
  const first = chat.locator('.chat__reply').first()
  await first.getByText('First.').click()
  await first.getByRole('button', { name: 'More for this reply' }).click()
  await page.getByRole('menuitem', { name: 'Keep this' }).click()
  await expect(first.locator('.app-extras-reply').frameLocator('iframe').locator('#payload')).toBeVisible()
  await page.waitForTimeout(400)
  expect(await scrolled()).toBe(0)

  // Not started, and still where the owner left it after a look further down.
  const opened = first.locator('.app-extras-reply').frameLocator('iframe')
  await opened.getByRole('button', { name: 'More 0' }).click()
  await chat.getByText('Line 79.', { exact: true }).scrollIntoViewIfNeeded()
  await page.waitForTimeout(400)
  await first.getByText('First.').scrollIntoViewIfNeeded()
  await expect(opened.getByRole('button', { name: 'More 1' })).toBeVisible()
})

test('an app wraps the message box and replaces the start screen, and Möbius’s own come back if it breaks', async ({ page, request }) => {
  const pageCode = await setUp(page, request)
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  await page.getByRole('button', { name: 'My own start screen' }).click()
  await expect(box).toHaveText('Plan my day')
  await expect(page.getByText('What\'s on your mind?')).toHaveCount(0)

  await openChat(page, ['Here.'])
  await page.getByRole('button', { name: 'Fill in' }).click()
  await expect(box).toHaveText('From Extras fixture')
  // Typing keeps the box it is in: nothing remounts between renders.
  await box.click()
  await page.keyboard.press('End')
  await page.keyboard.type(' and more')
  await expect(box).toHaveText('From Extras fixture and more')
  await page.getByRole('button', { name: 'Break' }).click()
  await expect(page.locator('.fixture-row')).toHaveCount(0)
  await expect(box).toHaveText('From Extras fixture and more')

  // Leaving a healthy page is not a hang; a start that finds one keeps the code off.
  await openChat(page, ['Here.'])
  await expect(page.locator('.fixture-row')).toBeVisible()
  const note = (id, name) => page.evaluate(async ([id, name]) => {
    const mine = (await navigator.locks.query()).held.find(lock => lock.name.startsWith('page-code-')).name
    localStorage.setItem('mobius:page-code-running', JSON.stringify([`${name || mine} ${id}`]))
  }, [id, name])
  await note(pageCode)
  const second = await page.context().newPage()
  await second.goto(page.url(), { waitUntil: 'domcontentloaded' })
  await expect(second.locator('.fixture-row'), 'another open window is not a hang').toBeVisible()
  await second.close()
  await note(pageCode, 'page-code-gone')
  let chat = await openChat(page, ['Here.'])
  await expect(chat.getByRole('button', { name: 'More for this reply' })).toHaveCount(1)
  await expect(box).toBeVisible()
  await expect(page.locator('.fixture-row')).toHaveCount(0)
  await page.evaluate(() => localStorage.removeItem('mobius:page-code-stopped'))

  chat = await openChat(page, ['Here.\n\n' + block('One')], '&safe=1')
  await expect(chat.locator('.md-app-block')).toContainText('View One')
  await expect(page.locator('.fixture-row, .fixture-reply, .app-extras-reply, .app-extra-frame, .app-extras-menu')).toHaveCount(0)
  await page.goto(`${BASE}/shell/?chat=${CHAT_ID}`, { waitUntil: 'domcontentloaded' })
  await expect(page.getByText('Opened without app additions'), 'the tab stays in it, and says so').toBeVisible()
  await expect(page.locator('.fixture-row')).toHaveCount(0)
  await page.getByRole('button', { name: 'Turn back on' }).click()
  await expect(page.locator('.fixture-row')).toBeVisible()
  await expect(page.getByText('Opened without app additions')).toHaveCount(0)
})

test('an app draws over a new chat while it is written, out of reach and without the words', async ({ page, request }) => {
  await setUp(page, request, { contributes: drawing })
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  const layer = page.locator('.new-chat-layer')
  const greeting = page.locator('.chat__empty-title')
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await expect(greeting).toBeVisible()
  await expect(layer).toHaveCount(0)
  await box.click()
  await page.keyboard.type('hello')
  await expect(layer).toHaveCSS('visibility', 'visible')
  const scene = async () => JSON.parse(await layer.frameLocator('iframe').locator('#scene').textContent())
  await expect.poll(async () => (await scene()).edits).toBeGreaterThan(0)
  const { composer, height, ...rest } = await scene()
  expect(composer.top).toBeLessThan(height)
  expect(rest.empty).toBe(false)
  expect(rest).not.toHaveProperty('text')
  expect(rest).not.toHaveProperty('caret')
  await expect(box, 'it never takes the keyboard').toBeFocused()
  const chat = await page.locator('.chat--empty').boundingBox()
  expect(await layer.boundingBox(), 'it covers the chat').toEqual(chat)
  const picture = page.locator('.chat__empty-glyph')
  await expect(picture, 'it may move the picture').toHaveCSS('rotate', '5deg')
  await expect(picture, 'only so far').toHaveCSS('scale', '1.25')
  await greeting.click() // refused by Playwright if the drawing were in the way
})

test('an app that may read a new chat is given its words and the caret', async ({ page, request }) => {
  await setUp(page, request, { contributes: drawing, capabilities: { 'chat.draft.read': { version: 1 } } })
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  await page.getByRole('textbox', { name: /message/i }).last().click()
  await page.keyboard.type('hello')
  const layer = page.locator('.new-chat-layer')
  await expect(layer).toHaveCSS('visibility', 'visible')
  const scene = async () => JSON.parse(await layer.frameLocator('iframe').locator('#scene').textContent())
  await expect.poll(async () => (await scene()).text).toBe('hello')
  expect((await scene()).caret).toEqual({ x: expect.any(Number), y: expect.any(Number) })
})

test('a refused first message brings the drawing back with the draft', async ({ page, request }) => {
  await setUp(page, request, { contributes: drawing })
  await page.route(/\/api\/chats\/[^/]+\/messages$/, route => route.request().method() !== 'POST' ? route.fallback()
    : route.fulfill({ status: 422, json: { detail: 'Refused' } }))
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await box.click()
  await page.keyboard.type('hello')
  const layer = page.locator('.new-chat-layer')
  await expect(layer).toHaveCSS('visibility', 'visible')
  const first = await layer.elementHandle()
  await page.getByRole('button', { name: /^send/i }).last().click()
  await expect.poll(() => first.evaluate(node => node.isConnected)).toBe(false)
  await expect(box).toHaveText('hello')
  await box.click()
  await page.keyboard.type('!')
  await expect(layer).toHaveCSS('visibility', 'visible')
})

test('a first message that waits to be sent ends the drawing', async ({ page, request }) => {
  await setUp(page, request, { contributes: drawing, capabilities: { 'chat.draft.read': { version: 1 } } })
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await box.click()
  await page.keyboard.type('hello')
  const layer = page.locator('.new-chat-layer')
  await expect(layer).toHaveCSS('visibility', 'visible')
  await disconnectDelivery(page, { alsoAbort: sent => sent.method() === 'POST' && /\/messages$/.test(sent.url()) })
  await page.getByRole('button', { name: /^send/i }).last().click()
  await expect(page.locator('.queued__row').filter({ hasText: 'hello' })).toBeVisible()
  await expect(page.locator('.chat__empty-title'), 'the chat still looks new').toBeVisible()
  await expect(layer).toHaveCount(0)
  await box.click()
  await page.keyboard.type('second one')
  await page.waitForTimeout(500)
  await expect(layer, 'the next message is not the first').toHaveCount(0)
})

test('a component in a reply sizes itself, keeps running while in use, and falls back when it breaks', async ({ page, request }) => {
  await setUp(page, request)
  const chat = await openChat(page, [`${lines(80)}\n\n${block('One')}\n\nBetween.\n\n${block('Two')}`])
  const drawn = label => chat.locator('.app-extra-frame').nth(label === 'One' ? 0 : 1)
  const inside = label => drawn(label).frameLocator('iframe')
  await drawn('Two').scrollIntoViewIfNeeded()
  expect(await payload(inside('Two'))).toEqual({ component: 'given', place: 'reply', data: { label: 'Two' } })
  await expect(chat.locator('.md-app-block')).toHaveCount(0)
  // It leads elsewhere only from a press in it, not by itself.
  await inside('One').getByRole('button', { name: 'Open app' }).evaluate(node => node.click())
  await page.waitForTimeout(400)
  await expect(chat).toBeVisible()
  const start = (await drawn('Two').boundingBox()).height
  await inside('Two').getByRole('button', { name: 'More 0' }).click()
  await inside('Two').getByRole('button', { name: 'More 1' }).click()
  await expect.poll(async () => (await drawn('Two').boundingBox()).height).toBeGreaterThan(start + 190)

  // One component of an app is in use at a time; the one it replaces starts over.
  await inside('Two').getByRole('button', { name: 'Start' }).click()
  await inside('One').getByRole('button', { name: 'Start' }).click()
  await expect(inside('One').getByRole('button', { name: 'Stop' })).toBeVisible()
  await expect(inside('Two').getByRole('button', { name: 'More 0' })).toBeVisible()

  // Scrolled away, the one in use keeps its document; the idle one is let go.
  await chat.getByText('Line 0.', { exact: true }).scrollIntoViewIfNeeded()
  await expect(drawn('Two').locator('iframe')).toHaveCount(0)
  await expect(drawn('One').locator('iframe')).toHaveCount(1)
  await drawn('One').scrollIntoViewIfNeeded()
  await expect(inside('One').getByRole('button', { name: 'Stop' })).toBeVisible()

  // One that breaks leaves the block's ordinary card, not an error page.
  for (const count of [0, 1, 2]) await inside('Two').getByRole('button', { name: `More ${count}` }).click()
  await expect(chat.locator('.md-app-block').filter({ hasText: 'View Two' })).toBeVisible()
  await expect(chat.locator('.app-extra-frame')).toHaveCount(1)
  await inside('One').getByRole('button', { name: 'Open app' }).click()
  await expect(page.frameLocator('iframe').getByText('Open', { exact: true })).toBeVisible()
})
