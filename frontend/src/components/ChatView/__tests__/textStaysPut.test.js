// Text stays where it is when something below it goes away (scroll contract
// R1): the room is left below it, the next text fills that room before anything
// moves, and the room is gone once the reader has scrolled away from it.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'text that stays put')

/** Scroll like a reader: `to` in pixels, or 'end'. */
const readerScroll = async (page, to) => {
  await page.evaluate(target => {
    const scroller = window.chatBox()
    const top = target === 'end' ? scroller.scrollHeight : scroller.scrollTop + target
    scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: top - scroller.scrollTop, bubbles: true }))
    scroller.scrollTop = top
  }, to)
  await page.waitForTimeout(400)
}

/** Watch where the last written text (or `selector`) is on every frame, from here on. */
const watch = (page, selector) => page.evaluate(target => {
  const text = target ? window.chatBox().querySelector(target)
    : [...window.chatBox().querySelectorAll('.chat__text')].findLast(node => node.textContent.startsWith('The changelog'))
  const seen = window.read = { text, top: text.getBoundingClientRect().top, down: 0, up: 0 }
  const look = () => {
    if (window.read !== seen) return
    requestAnimationFrame(look)
    const by = seen.text.getBoundingClientRect().top - seen.top
    seen.down = Math.max(seen.down, by)
    seen.up = Math.max(seen.up, -by)
  }
  look()
}, selector)
const moved = page => page.evaluate(() => ({ down: Math.round(window.read.down), up: Math.round(window.read.up), connected: window.read.text.isConnected }))
const still = { down: 0, up: 0, connected: true }
const room = page => page.evaluate(() => {
  return Math.round(window.chatBox().querySelector('.spacer-dynamic').getBoundingClientRect().height)
})

async function opened(run, items = 1) {
  const context = await shell.browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 1 })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=restart&items=${items}&long=1`)
    await page.waitForSelector('[data-request-id]', { timeout: 60000 })
    await settled(page)
    await page.evaluate(() => {
      window.chatBox = () => [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility())
    })
    await readerScroll(page, 'end')
    await run(page)
  } finally {
    await context.close()
  }
}

const waitArrives = async page => {
  await page.evaluate(() => window.turn.arm('ci'))
  await page.waitForSelector('.chat__waits .chat__wait-card')
  await page.waitForTimeout(400)
}
const waitLeaves = async page => {
  await page.evaluate(() => window.turn.stop())
  await page.waitForFunction(() => !document.querySelector('.chat__waits .chat__wait-card'))
  await page.waitForTimeout(400)
}

test('a row leaving above the message box leaves its room below the text', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  await waitArrives(page)
  const before = await room(page)
  await watch(page)
  await waitLeaves(page)
  assert.deepEqual(await moved(page), still)
  const left = await room(page) - before
  assert.ok(left > 20, `the row left ${left}px of room`)
  // Away and back: the reader's own scroll ends the room.
  await readerScroll(page, -600)
  await readerScroll(page, 'end')
  assert.equal(await room(page), before)
}))

test('a reader holding their place above the end is not moved either', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  await waitArrives(page)
  await readerScroll(page, -90)
  assert.equal(await page.evaluate(() => window.chatBox().dataset.scrollMode), 'ANCHOR_AT')
  await watch(page)
  await waitLeaves(page)
  assert.deepEqual(await moved(page), still)
}))

test('open questions that fill the view keep their place too', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  await page.setViewportSize({ width: 390, height: 520 })
  await page.waitForTimeout(400)
  await waitArrives(page)
  assert.equal(await page.evaluate(() => {
    const top = window.chatBox().getBoundingClientRect().top
    return [...window.chatBox().querySelectorAll('.chat__text')].some(node => node.getBoundingClientRect().bottom > top)
  }), false, 'only the questions are in view')
  await watch(page, '[data-scroll-anchor-key^="request:"]')
  await waitLeaves(page)
  assert.deepEqual(await moved(page), still)
}, 3))

test('a turn that ends without a word keeps the text, and the next words fill the room', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  const thinking = () => document.querySelector('.chat__thinking')
  await page.evaluate(() => window.turn.start('quiet-1'))
  await page.waitForFunction(thinking)
  await page.waitForTimeout(400)
  await watch(page)
  await page.evaluate(() => window.turn.end())
  await page.waitForFunction(() => !document.querySelector('.chat__thinking'))
  await page.waitForTimeout(1200)
  assert.deepEqual(await moved(page), still)
  await page.evaluate(() => window.turn.start('spoken-2'))
  await page.waitForFunction(() => window.turn.attached())
  await page.evaluate(() => window.turn.text('Done. '))
  await page.waitForTimeout(600)
  assert.equal((await moved(page)).down, 0)
}))

test('a resized view moves with its tail and keeps no room', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  const before = await room(page)
  await page.setViewportSize({ width: 390, height: 520 })
  await page.waitForTimeout(400)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(400)
  assert.ok(Math.abs(await room(page) - before) <= 1)
  assert.ok(await page.evaluate(() => {
    const scroller = window.chatBox()
    return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 2
  }), 'at the end again')
}))

test('a view that gets a little shorter loses the room first, not the place', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  await waitArrives(page)
  await waitLeaves(page)
  const left = await room(page)
  assert.ok(left > 20, `the row left ${left}px of room`)
  await watch(page)
  await page.setViewportSize({ width: 390, height: 844 - 12 })
  await page.waitForTimeout(400)
  assert.deepEqual(await moved(page), still)
  assert.ok(Math.abs(await room(page) - (left - 12)) <= 1)
}))

test('text that itself gets shorter never leaves the view mostly blank', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  // A running reply that fills the view; the open question stands aside.
  await page.evaluate(() => window.turn.start('long-1'))
  await page.waitForFunction(() => window.turn.attached())
  await page.evaluate(() => window.turn.text('More words about the notes and what changed in them. '.repeat(120)))
  await page.waitForTimeout(1500)
  await readerScroll(page, 'end')
  const end = await page.evaluate(async () => {
    const box = window.chatBox()
    const text = [...box.querySelectorAll('.chat__text')].at(-1)
    const top = text.getBoundingClientRect().top - box.getBoundingClientRect().top
    Object.assign(text.style, { maxHeight: `${60 - top}px`, overflow: 'hidden' })
    await new Promise(done => setTimeout(done, 400))
    return { at: text.getBoundingClientRect().bottom - box.getBoundingClientRect().top, half: box.clientHeight / 2, top }
  })
  assert.ok(end.top < 0, `the text starts above the view (${end.top})`)
  assert.ok(end.at >= end.half - 2, `the text ends at ${end.at} of a view with its middle at ${end.half}`)
}))

// A message sent into a reply cuts it in two. The page can hear of the second
// part from a read before its stream says so, and then keeps the first itself.
// What the server adds to that part while the turn goes on (a command that
// ended later) still shows on the next read.
test('a message sent into a reply does not hold back what is saved of the part above it', { skip: shell.skip, timeout: 90000 }, () => opened(async page => {
  await page.evaluate(() => window.turn.start('turn-cut'))
  await page.waitForFunction(() => window.turn.attached())
  await page.evaluate(() => window.turn.text('The first half.'))
  await page.waitForFunction(() => window.chatBox().textContent.includes('The first half.'))
  await page.evaluate(() => {
    window.server.state.queued = [{ role: 'user', cid: 'sent-into', ts: Date.now(), content: 'And the footer?' }]
    window.turn.take(400)
  })
  await page.waitForTimeout(600)
  await page.evaluate(() => window.turn.text('The second half.'))
  await page.waitForFunction(() => window.chatBox().textContent.includes('The second half.'))
  await page.evaluate(() => {
    window.server.savedText('turn-cut', 'The first half, checked.')
    // The agent withdraws its question, so the page reads the chat again.
    window.server.state.open = []
    window.server.changed()
  })
  await page.waitForFunction(() => window.chatBox().textContent.includes('The first half, checked.'), null, { timeout: 5000 })
}))
