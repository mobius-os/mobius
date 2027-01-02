// The agents in a shared chat work on one task together, in Chromium: giving the
// task above the message box, the line everyone sees with Stop, and the yes only
// the person themselves gives for their own agent. For the owner of the chat and
// a guest in a browser over sharedChats.fixture.jsx, and in a chat shared with
// the owner over ownAgent.fixture.jsx, where the yes stays out of the other
// Möbius's frame. With SHARED_CHATS_SHOTS=<dir>, each state is also saved there.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { mountedShell, settled } from './mountedShellHarness.js'

const PAGES = { shared: 'sharedChats.fixture.jsx', own: 'ownAgent.fixture.jsx' }
const shell = await mountedShell(url => PAGES[new URL(url, 'http://page').searchParams.get('fixture')] || PAGES.own, 'the mounted shared task test')
const { skip } = shell
const SHOTS = process.env.SHARED_CHATS_SHOTS || ''
const BOX = '.chat__pill textarea, .chat__pill [contenteditable="true"]'
const WISH = 'Find a weekend for all of us'

async function open(t, query, { width = 390, name = 'task' } = {}) {
  const context = await shell.browser.newContext({ viewport: { width, height: 780 }, isMobile: width < 1024, hasTouch: width < 1024 })
  t.after(() => context.close())
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
  await page.goto(`${shell.origin}/shell/?${query}`)
  return {
    page, errors,
    line: root => root.locator('.shared-task'),
    shot: async label => {
      if (!SHOTS) return
      await mkdir(SHOTS, { recursive: true })
      await page.screenshot({ path: join(SHOTS, `${name}-${width}-${label}.png`) })
    },
  }
}
const setTask = (target, changes) => target.evaluate(change => window.setTask(change), changes)
const until = (page, check, arg) => page.waitForFunction(check, arg, { timeout: 15000 })
const checked = locator => locator.getByRole('radio', { checked: true }).innerText()
const words = async root => (await root.locator(BOX).first().evaluate(node => (node.value ?? node.textContent).trim())).replace('Message Möbius…', '')

// A shell keeps chats drawn that are not on screen.
for (const width of [360, 1280]) {
  test(`the owner gives a task to every agent and can stop it (${width}px)`, { skip }, async t => {
    const { page, errors, line, shot } = await open(t, 'fixture=shared&chat=trip&sheet=people&task=1', { width, name: 'owner' })
    const here = page.locator('.chat').filter({ visible: true })
    await here.getByRole('radio', { name: 'Together' }).waitFor({ timeout: 60000 })
    assert.equal(await checked(here), 'Your agent')
    await here.getByRole('radio', { name: 'Together' }).click()
    await here.locator(BOX).first().fill(WISH)
    await settled(page)
    await shot('picked')

    // Refused, her words and her choice stay.
    await page.evaluate(() => { window.refuseTask = 'Nobody else in this chat has an agent of their own yet.' })
    await here.getByRole('button', { name: /^Send/ }).click()
    await here.getByText('Nobody else in this chat has an agent of their own yet.').waitFor()
    assert.equal(await words(here), WISH)
    assert.equal(await checked(here), 'Together')
    await page.evaluate(() => { window.refuseTask = null })
    await here.getByRole('button', { name: /^Send/ }).click()
    await until(page, () => window.sent.length === 2)
    assert.deepEqual(await page.evaluate(() => window.sent.map(body => [body.content, body.together])), [[WISH, true], [WISH, true]])
    // Only that one message was for all of them.
    await until(page, () => document.querySelector('.agent-choice [aria-checked="true"]')?.textContent === 'Your agent')

    await setTask(page, { by: '@sam', turn: { handle: '@sam', doing: 'working' }, your_turn: true })
    await line(here).getByText('Working together · your agent’s turn').waitFor()
    assert.equal(await line(here).locator('.shared-task__meta').innerText(), '1 of 10')
    assert.equal(await here.getByRole('radio', { name: 'Together' }).count(), 0, 'one task at a time')
    await setTask(page, { number: 2, turn: { handle: '@alice', doing: 'asking' }, your_turn: false })
    await line(here).getByText('Working together · @alice’s agent is asking @alice').waitFor()
    await settled(page)
    await shot('running')
    await line(here).getByRole('button', { name: 'Stop' }).click()
    await line(here).getByText('@sam stopped working together').waitFor()
    assert.equal(await line(here).getByRole('button').count(), 0)
    await here.getByRole('radio', { name: 'Together' }).waitFor()
    assert.deepEqual(errors, [])
  })
}

test('the owner is asked before her agent joins a guest’s task', { skip }, async t => {
  const { page, errors, line, shot } = await open(t, 'fixture=shared&chat=trip&sheet=people&task=1', { name: 'owner-asked' })
  const here = page.locator('.chat').filter({ visible: true })
  await here.getByRole('radio', { name: 'Together' }).waitFor({ timeout: 60000 })
  await setTask(page, { you: 'asked', people: [{ handle: '@sam', state: 'asked' }, { handle: '@alice', state: 'in' }] })
  const ask = here.getByRole('region', { name: 'Work together?' })
  await ask.getByText('@alice wants your agent to work on this too').waitFor()
  await ask.getByText('Find a weekend that suits us all, with trains.').waitFor()
  await settled(page)
  await shot('card')
  await page.evaluate(() => { window.taskDown = true })
  await ask.getByRole('button', { name: 'Let it join' }).click()
  await ask.getByText('That didn’t work. Try again.').waitFor()
  await page.evaluate(() => { window.taskDown = false })
  await ask.getByRole('button', { name: 'Let it join' }).click()
  await ask.waitFor({ state: 'detached' })
  assert.deepEqual((await page.evaluate(() => window.taskCalls)).filter(call => call.op === 'answer').at(-1), { op: 'answer', id: 't-1', yes: true, task: 'Find a weekend that suits us all, with trains.' })
  await line(here).waitFor()
  assert.deepEqual(errors, [])
})

test('a guest in a browser follows it and can stop it, and is never asked', { skip }, async t => {
  const { page, errors, line, shot } = await open(t, 'fixture=shared&as=guest&task=1', { name: 'browser-guest' })
  await page.locator('.chat-embed .chat__author-picture').first().waitFor({ timeout: 60000 })
  await setTask(page, { by: '@sam', you: null, turn: null, people: [{ handle: '@sam', state: 'in' }, { handle: '@bob', state: 'asked' }] })
  await line(page).getByText('Working together · waiting for @bob to join').waitFor()
  await settled(page)
  await shot('line')
  assert.equal(await page.getByRole('radio').count(), 0)
  assert.equal(await page.getByRole('region', { name: 'Work together?' }).count(), 0)
  await line(page).getByRole('button', { name: 'Stop' }).click()
  await line(page).getByText('@alice stopped working together').waitFor()
  assert.deepEqual(errors, [])
})

async function openReceived(page) {
  const shared = page.frameLocator('.received-chat__frame iframe')
  await page.locator('.chat__msg--user').first().waitFor({ timeout: 60000 })
  await settled(page)
  const row = page.locator('#drawer-list-panel .drawer__item').filter({ hasText: 'Weekend in Lisbon' })
  if (!(await page.getByRole('tab', { name: 'Shared' }).isVisible())) await page.getByRole('button', { name: 'Toggle navigation' }).click()
  if (!(await row.isVisible())) await page.getByRole('tab', { name: 'Shared' }).click()
  await row.click()
  await shared.getByText('Which dates suit you both?').waitFor({ timeout: 60000 })
  await settled(page)
  const frame = await (await page.locator('.received-chat__frame iframe').elementHandle()).contentFrame()
  return { shared, frame, own: page.locator('.own-agent') }
}

test('in a chat shared with her, a task for all of them starts with her own agent', { skip }, async t => {
  const { page, errors, shot } = await open(t, 'chat=notes&task=1', { width: 360, name: 'received' })
  const { shared, own } = await openReceived(page)
  await shared.locator(BOX).first().fill(WISH)
  await shared.getByRole('radio', { name: 'Together' }).click()
  await own.getByRole('radio', { name: 'Together', checked: true }).waitFor()
  await until(page, wish => document.querySelector('.own-agent .chat__pill')?.textContent.includes(wish), WISH)
  await settled(page)
  await shot('picked')
  await own.locator('.chat__pill button').last().click()
  await until(page, () => window.sent.length === 1)
  assert.deepEqual(await page.evaluate(() => [window.sent[0].content, window.sent[0].together]), [WISH, true])
  await own.getByRole('radio', { name: 'Your agent', checked: true }).waitFor()
  assert.deepEqual(errors, [])
})

test('her yes for her own agent is given outside the frame, and opens her agent', { skip }, async t => {
  const { page, errors, line, shot } = await open(t, 'chat=notes&task=1', { name: 'received-asked' })
  const { shared, frame, own } = await openReceived(page)
  const asked = { you: 'asked', people: [{ handle: '@alice', state: 'in' }, { handle: '@sam', state: 'asked' }] }
  await setTask(page, asked)
  assert.equal(await page.getByRole('region', { name: 'Work together?' }).count(), 0)
  await setTask(frame, asked) // The frame says that something moved.
  const ask = page.getByRole('region', { name: 'Work together?' })
  await ask.waitFor()
  assert.equal(await shared.getByRole('region', { name: 'Work together?' }).count(), 0)
  await line(shared).getByText('Working together · @alice’s agent’s turn').waitFor()
  await settled(page)
  const [card, box] = await Promise.all([ask.boundingBox(), page.locator('.received-chat__frame').boundingBox()])
  assert.ok(card.y + card.height <= box.y, 'the frame starts below it')
  await shot('card')
  // The frame has no way to say yes for her.
  await frame.evaluate(() => {
    for (const type of ['shared-task', 'pick-own-agent']) {
      window.parent.postMessage({ type: `moebius:chat-embed:${type}`, instanceId: window.instanceId, yes: true, id: 't-1' }, '*')
    }
  })
  await own.locator('.chat__pill').waitFor()
  assert.equal((await page.evaluate(() => window.taskCalls)).some(call => call.op !== 'look'), false)
  await ask.getByRole('button', { name: 'Let it join' }).click()
  await ask.waitFor({ state: 'detached' })
  assert.deepEqual((await page.evaluate(() => window.taskCalls)).find(call => call.op === 'answer'), { op: 'answer', id: 't-1', yes: true, task: 'Find a weekend that suits us all, with trains.' })
  await own.getByRole('radio', { name: 'Your agent', checked: true }).waitFor()
  await line(own).getByText('Working together · @alice’s agent’s turn').waitFor()
  await settled(page)
  await shot('joined')
  await line(own).getByRole('button', { name: 'Stop' }).click()
  await line(own).getByText('@sam stopped working together').waitFor()
  assert.deepEqual(errors, [])
})

test('her no leaves her where she was, and an older Möbius offers nothing', { skip }, async t => {
  const { page, errors } = await open(t, 'chat=notes&task=1', { width: 1280, name: 'received-no' })
  const { shared, frame, own } = await openReceived(page)
  await setTask(page, { you: 'asked' })
  await setTask(frame, { you: 'asked' })
  const ask = page.getByRole('region', { name: 'Work together?' })
  await ask.getByRole('button', { name: 'Not now' }).click()
  await ask.waitFor({ state: 'detached' })
  assert.equal(await own.count(), 0)
  assert.equal(await checked(shared), '@alice’s agent')

  const older = await open(t, 'chat=notes', { width: 1280 })
  await older.page.addInitScript(() => { window.noTasks = true })
  await older.page.reload()
  const there = await openReceived(older.page)
  await there.shared.getByRole('radio', { name: 'Your agent' }).waitFor()
  assert.equal(await there.shared.getByRole('radio', { name: 'Together' }).count(), 0)
  assert.deepEqual(errors, [])
})
