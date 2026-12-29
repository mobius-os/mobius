// The rows above the composer (Goal, helpers, waits, queued messages) in
// Chromium with the real components and CSS (footPanels.fixture.jsx):
// queued messages open to their full text and files, and a tap elsewhere in the
// chat closes whatever the rows opened.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'
import { LONG, footPages, settled } from './footPanelsPage.js'

const shell = await mountedShell(() => 'footPanels.fixture.jsx', 'the mounted queued messages test')
const { skip } = shell
const open = footPages(shell)

// A finger pressed at `from`, moved by `dy` and lifted. Input.synthesizeScrollGesture
// scrolls nothing in headless Chromium.
async function swipe(page, from, dy) {
  const session = await page.context().newCDPSession(page)
  const touch = (type, touchPoints) => session.send('Input.dispatchTouchEvent', { type, touchPoints })
  await touch('touchStart', [from])
  for (let step = 1; step <= 10; step += 1) {
    await touch('touchMove', [{ x: from.x, y: from.y + dy * step / 10 }])
    await page.waitForTimeout(16)
  }
  await touch('touchEnd', [])
  await page.waitForTimeout(300)
}

// About a phone's chat with its keyboard up, where an open message does not fit.
const SHORT = { width: 412, height: 448 }
const PARAGRAPH = 'When I tap outside it should close. Then the scroll should not show while it opens, and please none either with what the agent draws in the chat. Finally, can the condition that was met be green, because orange says that it needs my attention.'

test('a closed queue lists only the message being edited, also while it closes', { skip }, async () => {
  const queue = ['a', 'b', 'c', 'd'].map(cid => ({ cid, content: `Message ${cid}` }))
  const { context, page } = await open({ width: 390, height: 780, queue, ready: '.queued' })
  try {
    const rows = page.locator('.queued__row')
    await page.locator('.queued__hdr').click()
    await page.waitForFunction(() => !document.querySelector('.queued__row'))
    await page.evaluate(() => window.openChat.edit('b'))
    await settled(page)
    assert.deepEqual(await rows.locator('.queued__text').allTextContents(), ['Message b'])
    const closing = await page.evaluate(() => {
      window.openChat.edit(null)
      return [...document.querySelectorAll('.queued__text')].map(node => node.textContent)
    })
    assert.deepEqual(closing, ['Message b'], 'the others do not appear on the way out')
    await page.waitForFunction(() => !document.querySelector('.queued__row'))
    await page.locator('.queued__hdr').click()
    assert.equal(await rows.count(), 4)
  } finally { await context.close() }
})

test('a message that fits its line again does not open by itself later', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, ready: '.queued',
    queue: [{ cid: 'a', content: 'Then check the dark theme on the phone too, please' }] })
  try {
    await page.locator('button.queued__toggle').click()
    await page.setViewportSize({ width: 1280, height: 780 })
    await page.waitForSelector('div.queued__toggle')
    await page.setViewportSize({ width: 390, height: 780 })
    assert.equal(await page.locator('button.queued__toggle').getAttribute('aria-expanded'), 'false')
  } finally { await context.close() }
})

test('a row pressed again before it finished opening ends closed', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, waits: 1 })
  try {
    await settled(page)
    const row = page.locator('.chat__progress-rail .chat__progress-step--button')
    await row.evaluate(async node => {
      node.click()
      await new Promise(resolve => setTimeout(resolve, 80))
      node.click()
    })
    await page.waitForFunction(() => !document.querySelector('.chat__goal-plan'))
    assert.equal(await row.getAttribute('aria-expanded'), 'false')
    assert.equal(await page.evaluate(() => document.getAnimations()
      .filter(a => a.constructor === Animation).length), 0, 'and leaves no animation behind')
  } finally { await context.close() }
})

test('any queued message its line cannot show whole opens to its full text and files', { skip }, async () => {
  const queue = [
    { cid: 'fits', content: 'Short one' },
    { cid: 'cut', content: 'Then check the dark theme on the phone too, please' },
    { cid: 'lines', content: LONG },
    { cid: 'files', content: 'Use this', attachments: [{ name: 'notes.pdf', size: 4000, mime_type: 'application/pdf' }] },
    { cid: 'both', content: LONG, attachments: [{ name: 'screen.png', size: 4000, mime_type: 'image/png' }] },
  ]
  const { context, page } = await open({ width: 390, height: 780, queue, ready: '.queued' })
  try {
    const row = index => page.locator('.queued__row').nth(index)
    assert.equal(await row(0).locator('button.queued__toggle').count(), 0, 'nothing more to show')
    for (const [index, text] of [[1, queue[1].content], [2, LONG]]) {
      await row(index).locator('button.queued__toggle').click()
      await settled(page)
      assert.equal(await row(index).locator('.queued__full-text').textContent(), text)
    }
    await row(3).locator('button.queued__toggle').click()
    assert.match(await row(3).locator('.queued__full').innerText(), /notes\.pdf/)
    assert.equal(await row(3).locator('.queued__full-text').count(), 0, 'text its line already shows is not repeated')
    await row(4).locator('button.queued__toggle').click()
    await settled(page)
    assert.ok(await row(4).locator('.queued__full').evaluate(node => node.querySelector('.chat__attachments').getBoundingClientRect().bottom <= node.querySelector('.queued__full-text').getBoundingClientRect().top),
      'files show above the text, as in the chat')
    // The same message fits a wide screen.
    await page.setViewportSize({ width: 1280, height: 780 })
    await page.waitForFunction(() => !document.querySelectorAll('.queued__row')[1].querySelector('button.queued__toggle'))
  } finally { await context.close() }
})

test('a swipe over an opened message scrolls the queue to its start', { skip }, async () => {
  for (const extra of [0, 5]) {
    const queue = [{ cid: 'long', content: PARAGRAPH }, ...Array.from({ length: extra }, (_, index) => ({ cid: `m${index}`, content: `Message ${index}` }))]
    const { context, page } = await open({ ...SHORT, waits: 1, queue, touch: true })
    try {
      await settled(page)
      const list = page.locator('.queued__items')
      // A list that is itself too long is scrolled to the message first.
      await list.evaluate(node => { node.scrollTop = -node.scrollHeight })
      await page.locator('button.queued__toggle').first().click()
      await settled(page)
      const hidden = () => list.evaluate(node => node.getBoundingClientRect().top - node.querySelector('.queued__full-text').getBoundingClientRect().top)
      assert.ok(await hidden() > 0, `${extra}: the start of the message is out of view`)
      const box = await page.locator('.queued__full').evaluate(node => {
        const [text, items] = [node.getBoundingClientRect(), node.closest('.queued__items').getBoundingClientRect()]
        return { x: items.left + items.width / 2, y: (Math.max(text.top, items.top) + Math.min(text.bottom, items.bottom)) / 2 }
      })
      await swipe(page, box, 100)
      assert.ok(await hidden() <= 0, `${extra}: a swipe down brings the start into view (${await hidden()}px still hidden)`)
      assert.equal(await page.locator('button.queued__toggle').first().getAttribute('aria-expanded'), 'true', 'a swipe closes nothing')
    } finally { await context.close() }
  }
})

test('a tap elsewhere in the chat closes what the rows opened, and still does what it does', { skip }, async () => {
  const queue = [{ cid: 'a', content: PARAGRAPH }, { cid: 'b', content: LONG }]
  for (const [stack, sets] of [
    [{ waits: 1 }, [['goal'], ['wait'], ['message'], ['message', 'wait', 'goal']]],
    [{ helpers: 2 }, [['helpers'], ['message', 'helpers', 'goal']]],
  ]) {
    const { context, page } = await open({ width: 390, height: 900, ...stack, touch: true, queue })
    try {
      await settled(page)
      const rows = {
        goal: page.locator('.chat__progress-rail button[aria-expanded]'),
        helpers: page.locator('.chat__handoff-summary button'),
        wait: page.locator('.chat__wait-rows > .chat__wait-card .chat__wait-summary'),
        message: page.locator('button.queued__toggle').first(),
      }
      const isOpen = row => row.getAttribute('aria-expanded').then(value => value === 'true')
      const opened = () => page.locator('.chat__foot-rise:not([data-reserved])').count()
      const tops = () => Promise.all([...new Set(sets.flat())].map(async name => (await rows[name].boundingBox()).y))
      const resting = await tops()
      for (const names of sets) {
        for (const name of names) {
          await rows[name].click()
          await settled(page)
        }
        for (const name of names) assert.ok(await isOpen(rows[name]), `${name} stays open while another opens`)
        // Pressing inside, selecting text and scrolling the chat leave them open.
        // The card's own padding too, which lets a press through to the chat.
        for (const region of await page.locator('.chat__foot-rise:not([data-reserved])').all()) {
          const { x, y } = await region.boundingBox()
          await page.mouse.click(x + 2, y + 2)
        }
        await page.mouse.move(100, 20)
        await page.mouse.down()
        await page.mouse.move(180, 30, { steps: 3 })
        await page.mouse.up()
        await swipe(page, { x: 100, y: 60 }, -40)
        for (const name of names) assert.ok(await isOpen(rows[name]), `${name} stays open`)
        if (names[0] === 'wait') await page.touchscreen.tap(100, 4)
        else await page.mouse.click(100, 4)
        for (const name of names) assert.ok(!await isOpen(rows[name]), `a tap in the chat closes ${name}`)
        await page.waitForFunction(() => !document.querySelector('.chat__foot-rise:not([data-reserved])'))
        assert.deepEqual(await tops(), resting, `${names}: every row is back in its place`)
      }
      assert.ok(await page.locator('.queued__row').count(), 'the queue itself stays listed')
      // The message box is elsewhere too, and the tap still reaches it.
      await rows.goal.click()
      await settled(page)
      await page.locator('[data-composer]').evaluate(node => node.addEventListener('click', () => { window.reached = true }))
      await page.locator('[data-composer]').click()
      await page.waitForFunction(() => window.reached && !document.querySelector('.chat__foot-rise:not([data-reserved])'))
      assert.equal(await opened(), 0)
    } finally { await context.close() }
  }
})

test('what a row opens never draws a scrollbar', { skip }, async () => {
  const { context, page } = await open({ width: 1280, height: 420, waits: 3, objective: PARAGRAPH.repeat(5), queue: [{ cid: 'a', content: PARAGRAPH.repeat(5) }] })
  try {
    for (const row of ['button.queued__toggle', '.chat__wait-summary', '.chat__progress-rail button[aria-expanded]']) await page.locator(row).first().click()
    await settled(page)
    const bars = await page.evaluate(() => [...document.querySelectorAll('.chat__foot *')]
      .filter(node => node.scrollHeight > node.clientHeight + 1 && ['auto', 'scroll'].includes(getComputedStyle(node).overflowY))
      .map(node => [node.className, node.offsetWidth - node.clientWidth, getComputedStyle(node).scrollbarWidth]))
    assert.ok(bars.length >= 3, `the text, the waits and the message scroll: ${JSON.stringify(bars)}`)
    for (const [name, width, style] of bars) assert.deepEqual([width, style], [0, 'none'], `${name} shows none`)
  } finally { await context.close() }
})
