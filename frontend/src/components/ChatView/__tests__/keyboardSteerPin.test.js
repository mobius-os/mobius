// With the phone keyboard up, a message sent while a reply is live still goes
// to the top when it is steered in: the real App runs in Chromium over an
// in-page fake backend (keyboardSteerPin.fixture.jsx), and the keyboard is the
// window shrinking at the same width, as Android's resizes-content does.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'keyboardSteerPin.fixture.jsx', 'the mounted keyboard steer pin test')
const { skip } = shell

const PIN = 4
const PHONE = { width: 426, height: 860 }
const KEYBOARD = { width: 426, height: 520 }
const FIRST = 'Where should the new bed go?'
const NEXT = 'And the herbs?'
const chat = '[data-chat-surface="painted"][data-chat-id="pin"]'

// A chat whose first message is pinned with its reply live, then the keyboard.
async function pinnedWithKeyboard(run, { reply = '' } = {}) {
  const context = await shell.browser.newContext({ viewport: PHONE, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${chat} [data-key="a7"]`, { timeout: 60000 })
    await settled(page)
    await page.locator(`${chat} .chat__scroll`).evaluate(scroller => {
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 2000, bubbles: true }))
      scroller.scrollTop = scroller.scrollHeight
    })
    await settled(page)
    await type(page, FIRST)
    await page.locator(`${chat} .chat__send`).tap()
    await page.waitForFunction(() => window.turn.running)
    await page.locator(`${chat} .chat__msg--user`).filter({ hasText: FIRST }).waitFor()
    await settled(page)
    if (reply) {
      await page.evaluate(text => window.turn.say(text), reply)
      await settled(page)
    }
    await page.locator(`${chat} .chat__editor-content`).tap()
    await page.setViewportSize(KEYBOARD)
    await settled(page)
    const first = await latest(page)
    assert.ok(first.text.startsWith(FIRST) && Math.abs(first.top - PIN) <= 1, `the first message holds its pin as the keyboard opens: ${JSON.stringify(first)}`)
    await run(page)
  } finally { await context.close() }
}

const type = (page, text) => page.locator(`${chat} .chat__editor-content`).fill(text)

async function queue(page, text) {
  const queued = await page.evaluate(() => window.turn.queued.length)
  await type(page, text)
  await page.locator(`${chat} .chat__send`).tap()
  await page.waitForFunction(count => window.turn.queued.length > count, queued)
  await settled(page)
}

async function steer(page, text) {
  await page.locator(`${chat} .chat__steer:not([disabled])`).tap()
  await steered(page, text)
}

// The message's row is in the transcript, after the cut.
async function steered(page, text) {
  await page.locator(`${chat} .chat__msg--user:not([data-steer-pending])`).filter({ hasText: text }).waitFor()
  await settled(page)
}

const latest = page => page.locator(`${chat} .chat__scroll`).evaluate(scroller => {
  const last = [...scroller.querySelectorAll('.chat__msg--user')].at(-1)
  return {
    text: last.textContent.trim(),
    mode: scroller.dataset.scrollMode,
    top: Math.round(last.offsetTop - scroller.scrollTop),
    gap: Math.round(scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight),
    height: scroller.clientHeight,
  }
})

// At the top with the keyboard up, and still there once it closes.
async function assertPinned(page, text) {
  for (const [keyboard, size] of [['up', KEYBOARD], ['closed', PHONE]]) {
    await page.setViewportSize(size)
    await settled(page)
    const landed = await latest(page)
    assert.ok(landed.text.startsWith(text), JSON.stringify(landed))
    assert.ok(Math.abs(landed.top - PIN) <= 1, `at the top, keyboard ${keyboard}: ${JSON.stringify(landed)}`)
  }
}

// Taller than the room above the keyboard, shorter than the whole screen.
const HALF_SCREEN = 'The gate side gets the most light in the afternoon. '.repeat(14)

for (const [length, reply] of [['short', ''], ['half-screen', HALF_SCREEN]]) {
  test(`a queued message steered in under a ${length} reply goes to the top`, { skip }, () => pinnedWithKeyboard(async page => {
    await queue(page, NEXT)
    await steer(page, NEXT)
    await assertPinned(page, NEXT)
  }, { reply }))

  test(`a message steered in directly under a ${length} reply goes to the top`, { skip }, () => pinnedWithKeyboard(async page => {
    await type(page, NEXT)
    await page.keyboard.press('Control+Enter')
    await steered(page, NEXT)
    await assertPinned(page, NEXT)
  }, { reply }))

  test(`the second of two messages queued under a ${length} reply goes to the top when steered alone`, { skip }, () => pinnedWithKeyboard(async page => {
    await queue(page, NEXT)
    await queue(page, 'Mint too?')
    await page.locator(`${chat} .queued__hdr`).tap()
    await settled(page)
    await page.locator(`${chat} .queued__steer`).last().tap()
    await steered(page, 'Mint too?')
    await assertPinned(page, 'Mint too?')
  }, { reply }))

  test(`a message queued after a steer under a ${length} reply goes to the top when steered`, { skip }, () => pinnedWithKeyboard(async page => {
    await queue(page, NEXT)
    await steer(page, NEXT)
    await queue(page, 'Mint too?')
    await steer(page, 'Mint too?')
    await assertPinned(page, 'Mint too?')
  }, { reply }))
}

test('a reader who scrolled up keeps their place when a message is steered in', { skip }, () => pinnedWithKeyboard(async page => {
  await page.locator(`${chat} .chat__scroll`).evaluate(scroller => {
    scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -400, bubbles: true }))
    scroller.scrollTop -= 400
  })
  await settled(page)
  await page.waitForFunction(selector => document.querySelector(selector).dataset.scrollMode === 'ANCHOR_AT', `${chat} .chat__scroll`)
  const before = await page.locator(`${chat} .chat__scroll`).evaluate(scroller => Math.round(scroller.scrollTop))
  await queue(page, NEXT)
  await steer(page, NEXT)
  assert.equal(await page.locator(`${chat} .chat__scroll`).evaluate(scroller => Math.round(scroller.scrollTop)), before)
}))

test('a steer tap that lands as the connection drops leaves the message queued', { skip }, () => pinnedWithKeyboard(async page => {
  await queue(page, NEXT)
  await page.locator(`${chat} .queued__steer:not([disabled])`).waitFor()
  // One task: the tap reaches the control before React can hide it.
  await page.evaluate(selector => {
    const button = document.querySelector(selector)
    window.dispatchEvent(new Event('offline'))
    button.click()
  }, `${chat} .queued__steer`)
  await settled(page)
  assert.deepEqual(await page.evaluate(() => window.turn.queued), [NEXT], 'no steer was sent')
  await page.locator(`${chat} .queued__row`).filter({ hasText: NEXT }).waitFor()
  assert.equal(await page.locator(`${chat} [data-steer-pending]`).count(), 0)
  // Once the connection is back the same control works.
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await page.locator(`${chat} .queued__steer:not([disabled])`).tap()
  await steered(page, NEXT)
}))
