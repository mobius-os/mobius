// Switching between Standard and Builder shows the chat as it stands from the
// first painted frame. Each world keeps its own copy of the chat and the hidden
// one is not updated, so it must catch up before it is shown, not after its own
// server read: that late correction is what the owner saw as jitter, gone once
// both copies had been shown. The real App runs in Chromium over an in-page
// fake backend (builderSwitchPin.fixture.jsx) whose reads are slow here, as on
// a phone, so a copy that waits for one paints its old state meanwhile.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import * as paneModel from '../../Shell/paneModel.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'the mounted Builder switch frames test')
const { skip } = shell

const surface = world => `[data-chat-surface="painted"][data-chat-world="${world}"][data-chat-id="pin"]`
const workspace = paneModel.serializeWorkspace(paneModel.setSingleScreen(
  paneModel.seedFromFlatTabs([{ kind: 'chat', id: 'pin' }]), { kind: 'chat', id: 'pin' },
))
const GOAL = { id: 'g1', revision: 1, objective: 'Plant the beds', status: 'active', plan: null }
const WAITS = [{ id: 'w1', chat_id: 'pin', kind: 'timer', status: 'armed', description: 'the soil test comes back', created_at: new Date().toISOString(), deadline_at: new Date(Date.now() + 7200000).toISOString() }]
const LINES = 'A line about the new bed by the gate and what grows there.\n\n'

async function open({ goal = null, waits = [] } = {}) {
  const context = await shell.browser.newContext({ viewport: { width: 412, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  await context.addInitScript(([key, value, pinGoal, pinWaits]) => {
    localStorage.setItem(key, value)
    Object.assign(window, { pinGoal, pinWaits })
  }, [paneModel.STORAGE_KEY, workspace, goal, waits])
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${shell.origin}/shell/`)
  await page.waitForSelector(`${surface('standard')} [data-key="a7"]`, { timeout: 60000 })
  await settled(page)
  return { context, page }
}

/** Switch worlds and return every distinct state the arriving chat was painted
 * in: its rows above the message box, whether its transcript showed, and what
 * its last message said and where that ended. */
async function flip(page, world) {
  await page.evaluate(selector => {
    window.readLatency = 400
    window.frames_ = []
    const sample = () => {
      if (!window.frames_) return
      const painted = document.querySelector(selector)
      if (painted) {
        const last = [...painted.querySelectorAll('.chat__list .chat__msg')].at(-1)
        const state = JSON.stringify({
          rows: [...painted.querySelectorAll('.chat__foot-row, .chat__progress-rail, .queued')].map(row => row.textContent.trim()),
          shown: painted.querySelector('.chat__scroll:not([aria-hidden="true"])')?.checkVisibility({ checkVisibilityCSS: true }) === true,
          stop: !!painted.querySelector('.chat__stop'),
          answerable: !!painted.querySelector('.qcard__submit:enabled'),
          last: last?.textContent,
          lastEnds: last && Math.round(last.getBoundingClientRect().bottom),
        })
        if (window.frames_.at(-1) !== state) window.frames_.push(state)
      }
      requestAnimationFrame(sample)
    }
    requestAnimationFrame(sample)
  }, surface(world))
  await page.getByRole('button', { name: 'Toggle navigation', exact: true }).focus()
  await page.keyboard.press('Shift+Enter')
  await page.waitForSelector(surface(world), { timeout: 10000 })
  await settled(page, 30)
  return page.evaluate(() => {
    const frames = window.frames_
    window.frames_ = null
    window.readLatency = 20
    return frames.map(frame => JSON.parse(frame))
  })
}

async function send(page, world, text) {
  const painted = page.locator(surface(world))
  await painted.locator('.chat__editor-content').fill(text)
  await painted.locator('.chat__send').click()
}

const once = (frames, what) => assert.equal(frames.length, 1, `${what} is right from its first frame: ${JSON.stringify(frames, null, 1)}`)

test('the Goal and what the chat waits for are there from the first frame', { skip }, async () => {
  const { context, page } = await open({ goal: GOAL, waits: WAITS })
  try {
    const first = await flip(page, 'builder')
    assert.ok(first.at(-1).rows.some(row => row.includes('Plant the beds')), JSON.stringify(first))
    once(first, 'the first switch to Builder')
    once(await flip(page, 'standard'), 'the switch back')
  } finally { await context.close() }
})

test('a reply being written is there, in place, from the first frame', { skip }, async () => {
  const { context, page } = await open()
  try {
    await send(page, 'standard', 'Where should the new bed go?')
    await page.waitForFunction(() => window.turn.attached)
    await page.evaluate(text => window.turn.say(text), LINES.repeat(3))
    await settled(page)
    once(await flip(page, 'builder'), 'the reply so far in Builder')
    await page.evaluate(text => window.turn.say(text), LINES.repeat(3))
    await settled(page)
    once(await flip(page, 'standard'), 'the longer reply back in Standard')
  } finally { await context.close() }
})

test('a message queued before the switch is still in the queue from the first frame', { skip }, async () => {
  const { context, page } = await open()
  try {
    await send(page, 'standard', 'Where should the new bed go?')
    await page.waitForFunction(() => window.turn.attached)
    await settled(page)
    await send(page, 'standard', 'And the herbs?')
    await page.waitForFunction(() => window.turn.queued.length === 1)
    await settled(page)
    const frames = await flip(page, 'builder')
    assert.ok(frames.at(-1).rows.some(row => row.includes('And the herbs?')), JSON.stringify(frames))
    once(frames, 'the queue in Builder')
  } finally { await context.close() }
})

test('a reply that finished meanwhile is shown finished from the first frame', { skip }, async () => {
  const { context, page } = await open()
  try {
    await send(page, 'standard', 'Where should the new bed go?')
    await page.waitForFunction(() => window.turn.attached)
    await settled(page)
    await flip(page, 'builder')
    await page.evaluate(text => window.turn.say(text), LINES.repeat(3))
    await page.evaluate(() => window.turn.end())
    await page.locator(`${surface('builder')} .chat__stop`).waitFor({ state: 'hidden' })
    await settled(page)
    const frames = await flip(page, 'standard')
    assert.equal(frames.at(-1).stop, false)
    assert.equal(frames.at(-1).last.split('A line about the new bed').length, 4)
    once(frames, 'the finished reply in Standard')
  } finally { await context.close() }
})

test('a question the reply asked can be answered from the first frame until it is', { skip }, async () => {
  const { context, page } = await open()
  const answerable = world => page.locator(`${surface(world)} .qcard__submit:enabled`)
  try {
    await send(page, 'standard', 'Where should the new bed go?')
    await page.waitForFunction(() => window.turn.attached)
    await settled(page)
    await page.evaluate(() => window.turn.ask())
    await answerable('standard').waitFor()
    await settled(page)
    const first = await flip(page, 'builder')
    assert.equal(first.at(-1).answerable, true, JSON.stringify(first))
    once(first, 'the question in Builder')
    // Nothing can be read now, so what the copy brings along must be enough.
    await page.evaluate(() => window.outage(true))
    const offline = await flip(page, 'standard')
    assert.deepEqual(offline.map(frame => frame.answerable), offline.map(() => true), 'the question in Standard, offline')
    await page.evaluate(() => window.outage(false))
    await settled(page)
    await page.evaluate(() => window.turn.answered())
    await answerable('standard').waitFor({ state: 'detached' })
    await settled(page)
    const answered = await flip(page, 'builder')
    assert.deepEqual(answered.map(frame => frame.answerable), answered.map(() => false), 'the answered question in Builder')
  } finally { await context.close() }
})

test('Stop and Steer keep their place but wait for the server', { skip }, async () => {
  const { context, page } = await open()
  try {
    await send(page, 'standard', 'Where should the new bed go?')
    await page.waitForFunction(() => window.turn.attached)
    await send(page, 'standard', 'And the herbs?')
    await page.waitForFunction(() => window.turn.queued.length === 1)
    await settled(page)
    const controls = page.locator(`${surface('builder')} :is(.chat__stop, .chat__steer, .queued__steer)`)
    // The arriving copy's check is held until both controls were tried.
    await page.evaluate(() => { window.readLatency = 5000 })
    await page.getByRole('button', { name: 'Toggle navigation', exact: true }).focus()
    await page.keyboard.press('Shift+Enter')
    await controls.first().waitFor({ timeout: 4000 })
    const early = await controls.evaluateAll(buttons => buttons.map(button => {
      // A disabled button still gets touchend.
      button.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true }))
      return button.disabled
    }))
    assert.deepEqual(early, early.map(() => true))
    assert.ok(early.length >= 2, `the row's arrow and the composer's button: ${early.length}`)
    await page.evaluate(() => { window.readLatency = 20 })
    await settled(page)
    assert.deepEqual(await page.evaluate(() => window.turn.acted), [], 'nothing was stopped or steered')
    await controls.first().waitFor()
    await page.waitForFunction(selector => [...document.querySelectorAll(selector)].every(button => !button.disabled),
      `${surface('builder')} :is(.chat__stop, .chat__steer, .queued__steer)`)
  } finally { await context.close() }
})
