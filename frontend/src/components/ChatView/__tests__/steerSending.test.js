// A steered message can wait for the agent: a compaction holds its cut for many
// seconds. Until then it must show on its way in exactly one place: "Sending…"
// under its row while the reader can see that, else a row above the chat box (a
// reader who has scrolled up keeps their place when they steer). The real App runs in Chromium over an in-page fake backend
// (keyboardSteerPin.fixture.jsx).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'keyboardSteerPin.fixture.jsx', 'the mounted steer sending test')
const { skip } = shell

const NEXT = 'And the herbs?'
const chat = '[data-chat-surface="painted"][data-chat-id="pin"]'
const type = (page, text) => page.locator(`${chat} .chat__editor-content`).fill(text)
const sending = page => page.locator(`${chat} .chat__foot .queued`).filter({ hasText: NEXT }).filter({ hasText: 'Sending…' })
const pendingRow = page => page.locator(`${chat} .chat__msg--user[data-steer-pending]`)

const scrollBy = async (page, delta) => {
  await page.locator(`${chat} .chat__scroll`).evaluate((scroller, by) => {
    scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: by, bubbles: true }))
    scroller.scrollTop += by
  }, delta)
  await settled(page)
}
const place = page => page.locator(`${chat} .chat__scroll`).evaluate(scroller => Math.round(scroller.scrollTop))

// The transcript row says so, and that line is in view above the foot.
async function assertInlineOnly(page) {
  await pendingRow(page).getByText('Sending…').waitFor()
  await settled(page)
  const note = await pendingRow(page).getByText('Sending…').boundingBox()
  const foot = await page.locator(`${chat} .chat__foot`).boundingBox()
  assert.ok(note.y >= 0 && note.y + note.height <= foot.y, `the line is in view: ${JSON.stringify({ note, foot })}`)
  assert.equal(await sending(page).count(), 0, 'and the message is not shown a second time')
}

// Counts the frames from now on in which `bad` holds.
const watchFrames = (page, bad, args) => page.evaluate(([source, values]) => {
  const test = new Function('values', `return ${source}`)
  window.badFrames = 0
  const tick = () => {
    if (test(values)) window.badFrames += 1
    window.frameWatch = requestAnimationFrame(tick)
  }
  window.frameWatch = requestAnimationFrame(tick)
}, [bad, args])
const badFrames = page => page.evaluate(() => { cancelAnimationFrame(window.frameWatch); return window.badFrames })

// A reply is live, its cut held, with the reader `up` pixels above the end.
async function duringReply(up, run, { sentences = 60 } = {}) {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${chat} [data-key="a7"]`, { timeout: 60000 })
    await settled(page)
    await scrollBy(page, 100000)
    await type(page, 'Where should the new bed go?')
    await page.locator(`${chat} .chat__send`).tap()
    await page.waitForFunction(() => window.turn.running)
    await settled(page)
    await page.evaluate(count => {
      window.turn.holdCut = true
      window.turn.say('The gate side gets the most light in the afternoon. '.repeat(count))
    }, sentences)
    await settled(page)
    await scrollBy(page, 100000)
    if (up) await scrollBy(page, -up)
    await run(page)
  } finally { await context.close() }
}

async function queue(page) {
  await type(page, NEXT)
  await page.locator(`${chat} .chat__send`).tap()
  await page.waitForFunction(() => window.turn.queued.length === 1)
  await settled(page)
}

async function assertDelivered(page) {
  await page.evaluate(() => window.turn.cutNow())
  await page.locator(`${chat} .chat__msg--user:not([data-steer-pending])`).filter({ hasText: NEXT }).waitFor({ state: 'attached' })
  await settled(page)
  assert.equal(await sending(page).count(), 0, 'the note goes once the agent has the message')
}

test('a queued message steered while scrolled up says Sending… in place of its row until the cut', { skip }, () => duringReply(300, async page => {
  await queue(page)
  const before = await place(page)
  const iconY = row => row.locator('.queued__toggle > svg').first().evaluate(icon => icon.getBoundingClientRect().y)
  const queuedIconY = await iconY(page.locator(`${chat} .chat__foot .queued`))
  // Every frame from the tap on shows the message somewhere above the chat box.
  await watchFrames(page, '!document.querySelector(values[0])?.textContent.includes(values[1])', [`${chat} .chat__foot`, NEXT])
  await page.locator(`${chat} .chat__steer:not([disabled])`).tap()
  await sending(page).waitFor()
  assert.ok(Math.abs(await iconY(sending(page)) - queuedIconY) < 1, 'the leading icon holds its place on the line')
  await page.evaluate(() => window.turn.event({ type: 'context_compacted', provider: 'codex' }))
  await settled(page)
  assert.equal(await sending(page).count(), 1, 'a compaction does not end the wait')
  assert.equal(await badFrames(page), 0, 'the message never disappears from the foot')
  assert.equal(await place(page), before, 'the reader keeps their place')
  await assertDelivered(page)
}))

test('a message steered straight from the chat box while scrolled up says Sending… once it is slow', { skip }, () => duringReply(300, async page => {
  await type(page, NEXT)
  await page.keyboard.press('Control+Enter')
  await pendingRow(page).waitFor({ state: 'attached' })
  assert.equal(await sending(page).count(), 0, 'a steer the agent takes at once needs no row')
  await sending(page).waitFor()
  await assertDelivered(page)
}))

test('a message steered from the end waits in the conversation, never above the chat box', { skip }, () => duringReply(0, async page => {
  await queue(page)
  await watchFrames(page, '!!document.querySelector(values[0])', [`${chat} .queued--sending`])
  await page.locator(`${chat} .chat__steer:not([disabled])`).tap()
  await assertInlineOnly(page)
  assert.equal(await badFrames(page), 0)
  await assertDelivered(page)
}))

test('a reader a little above the end still sees a short reply\'s steered row, so nothing shows above the chat box', { skip }, () => duringReply(40, async page => {
  await queue(page)
  await page.locator(`${chat} .chat__steer:not([disabled])`).tap()
  await assertInlineOnly(page)
  await assertDelivered(page)
}, { sentences: 1 }))

test('the note follows the reader: to the row, and away from it again', { skip }, () => duringReply(300, async page => {
  await queue(page)
  await page.locator(`${chat} .chat__steer:not([disabled])`).tap()
  await sending(page).waitFor()
  await scrollBy(page, 100000)
  await assertInlineOnly(page)
  const height = () => page.locator(`${chat} .chat__msg--user`).filter({ hasText: NEXT }).evaluate(row => row.getBoundingClientRect().height)
  const waiting = await height()
  await scrollBy(page, -1200)
  await sending(page).waitFor()
  await assertDelivered(page)
  assert.equal(await height(), waiting, 'the row keeps its height when the agent takes it')
}))
