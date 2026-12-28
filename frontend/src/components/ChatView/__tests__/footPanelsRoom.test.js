// The rows above the composer (Goal, helpers, waits, queued messages) in
// Chromium with the real components and CSS (footPanels.fixture.jsx):
// however much is open, the rows share the chat's height and settle at sizes
// that keep every one of them, and what floats above them, on screen.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'
import { LONG, footPages, settled } from './footPanelsPage.js'

const shell = await mountedShell(() => 'footPanels.fixture.jsx', 'the mounted foot panels room test')
const { skip } = shell
const open = footPages(shell)

test('a Goal without a plan opens to its whole text over the chat', { skip }, async () => {
  const objective = 'Prepare the release, check every screen on a phone and on a desktop, and write down what changed for the people who use it. '.repeat(2).trim()
  const { context, page } = await open({ width: 390, height: 780, objective, ready: '.chat__progress-rail' })
  try {
    await settled(page)
    const row = page.locator('.chat__progress-rail button[aria-expanded]')
    const { y } = await row.boundingBox()
    const reserved = await page.evaluate(() => window.openChat.restingHeight())
    await row.click()
    await settled(page)
    assert.equal(await page.locator('.chat__progress-text').innerText(), objective)
    assert.equal((await row.boundingBox()).y, y)
    assert.equal(await page.evaluate(() => window.openChat.restingHeight()), reserved)
    await row.click()
    await page.waitForFunction(() => !document.querySelector('.chat__progress-text'))
  } finally { await context.close() }
})

test('a Goal text taller than its limit scrolls with the wheel', { skip }, async () => {
  const objective = Array.from({ length: 60 }, (_, i) => `Step ${i + 1} of a pasted brief.`).join('\n')
  const { context, page } = await open({ width: 390, height: 780, objective, ready: '.chat__progress-rail' })
  try {
    await page.locator('.chat__progress-rail button[aria-expanded]').click()
    await settled(page)
    const box = await page.locator('.chat__progress-text').boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.wheel(0, 120)
    await page.waitForFunction(() => document.querySelector('.chat__progress-text').scrollTop > 100, null, { timeout: 5000 })
  } finally { await context.close() }
})

test('however much is open, every row stays inside the chat and shows something', { skip }, async () => {
  const long = Array.from({ length: 15 }, (_, i) => `Line ${i + 1} of a long message.`).join('\n')
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: long }]
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const WAIT = '.chat__wait-card .chat__wait-summary >> nth=-1'
  const MESSAGE = 'button.queued__toggle'
  // The last two with reduced motion, which index.css turns into 1ms transitions.
  for (const [width, height, still] of [[390, 780], [390, 664], [390, 350], [1280, 720], [390, 664, true], [1280, 720, true]]) {
    for (const order of still ? [[WAIT, MESSAGE, GOAL]] : [[WAIT, MESSAGE, GOAL], [MESSAGE, WAIT, GOAL], [GOAL, MESSAGE, WAIT]]) {
      const { context, page } = await open({ width, height, still, waits: 2, queue })
      try {
        await settled(page)
        const reserved = await page.evaluate(() => window.openChat.restingHeight())
        for (const selector of order) {
          const row = page.locator(selector)
          const { y } = await row.boundingBox()
          await row.click()
          await settled(page)
          const at = `${selector} in ${order.indexOf(selector) + 1}. place at ${width}x${height}${still ? ', reduced motion' : ''}`
          assert.ok(Math.abs((await row.boundingBox()).y - y) < 1, `${at}: stays put`)
          const top = (await page.locator(GOAL).boundingBox()).y
          assert.ok(top >= 0, `${at}: the top row is on screen (${top})`)
          assert.equal(await page.evaluate(() => window.openChat.restingHeight()), reserved, `${at}: over the chat`)
        }
        const seen = await page.evaluate(() => [...document.querySelectorAll('.chat__foot-rise:not([data-reserved])')].map(region => {
          const box = region.getBoundingClientRect()
          const list = region.closest('.chat__waits, .queued__items')?.getBoundingClientRect()
          return Math.min(box.bottom, list?.bottom ?? Infinity) - Math.max(box.top, list?.top ?? 0)
        }))
        assert.equal(seen.length, 3)
        // With a phone's keyboard up, the closed rows alone nearly fill the chat.
        assert.ok(seen.every(px => px > (height < 400 ? 10 : 40)), `each shows what it opened at ${width}x${height} (${seen})`)
        // A shorter pane (a keyboard, a longer draft) takes the room back, and
        // the sizes settle: nothing keeps measuring and resizing the foot.
        if (height < 400) continue
        await page.setViewportSize({ width, height: height - 40 })
        await page.waitForFunction(goal => document.querySelector(goal).getBoundingClientRect().top >= 0, GOAL, { timeout: 5000 })
        assert.equal(await page.evaluate(async () => {
          const wait = ms => new Promise(resolve => setTimeout(resolve, ms))
          await wait(200)
          let writes = 0
          new MutationObserver(records => { writes += records.length }).observe(document.querySelector('.chat__foot'),
            { subtree: true, attributes: true, attributeFilter: ['style'] })
          await wait(150)
          return writes
        }), 0, 'the foot is at rest')
      } finally { await context.close() }
    }
  }
})

test('a row that takes room from an open one above moves it straight to its new place', { skip }, async () => {
  const long = Array.from({ length: 15 }, (_, i) => `Line ${i + 1} of a long message.`).join('\n')
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: long }]
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const WAIT = '.chat__wait-card .chat__wait-summary >> nth=-1'
  const MESSAGE = 'button.queued__toggle'
  const QUEUE = '.queued__hdr'
  for (const [width, height] of [[390, 664], [1280, 640]]) {
    for (const [first, last, closed] of [[[GOAL, WAIT], MESSAGE], [[GOAL, MESSAGE], WAIT], [[WAIT], MESSAGE], [[GOAL, WAIT], QUEUE, true]]) {
      const { context, page } = await open({ width, height, waits: 3, queue })
      try {
        await settled(page)
        const gone = () => page.waitForFunction(() => !document.querySelector('.queued__row'))
        if (closed) { await page.locator(QUEUE).click(); await gone() }
        for (const selector of first) { await page.locator(selector).click(); await settled(page) }
        for (const way of ['opens', 'closes']) {
          const row = await page.locator(last).elementHandle()
          const tops = await page.evaluate(async node => {
            const marks = [document.querySelector('.chat__progress-rail button[aria-expanded]'), ...document.querySelectorAll('.chat__wait-summary')]
            const now = () => marks.map(mark => mark.getBoundingClientRect().top)
            const seen = [now()]
            node.click()
            for (let i = 0; i < 40; i += 1) {
              await new Promise(requestAnimationFrame)
              await new Promise(resolve => setTimeout(resolve))
              seen.push(now())
            }
            return seen
          }, row)
          // No mark ever leaves the span between where it was and where it ends.
          for (const mark of tops[0].keys()) {
            const path = tops.map(frame => frame[mark])
            const [low, high] = [Math.min(path[0], path.at(-1)) - 2, Math.max(path[0], path.at(-1)) + 2]
            assert.ok(path.every(y => y >= low && y <= high), `${last} ${way} at ${width}x${height}, after ${first}: line ${mark} goes ${path.map(Math.round).join(' ')}`)
          }
        }
      } finally { await context.close() }
    }
  }
})

test('a browser without @property gives the rows the same sizes', { skip }, async () => {
  const queue = Array.from({ length: 14 }, (_, i) => ({ cid: `q${i}`, content: `${i + 1}. ${LONG}` }))
  const sizes = []
  for (const registered of [true, false]) {
    const { context, page } = await open({ width: 390, height: 780, waits: 3, queue })
    try {
      if (!registered) assert.equal(await page.evaluate(() => {
        let removed = 0
        for (const sheet of document.styleSheets) for (let i = sheet.cssRules.length - 1; i >= 0; i -= 1) {
          if (sheet.cssRules[i].name?.startsWith('--foot-')) { sheet.deleteRule(i); removed += 1 }
        }
        return removed
      }), 2)
      const measure = () => page.evaluate(() => [window.openChat.restingHeight(),
        ...[...document.querySelectorAll('.chat__foot, .chat__waits, .queued__items, .chat__goal-plan')].map(node => node.offsetHeight)])
      await settled(page)
      const seen = [await measure()]
      for (const selector of ['.chat__progress-rail button[aria-expanded]', '.chat__wait-card .chat__wait-summary >> nth=-1', 'button.queued__toggle >> nth=-1']) {
        await page.locator(selector).click()
        await settled(page)
        seen.push(await measure())
      }
      sizes.push(seen)
    } finally { await context.close() }
  }
  assert.deepEqual(sizes[1], sizes[0])
})

test('with reduced motion, closing the queue gives its room back in one step', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, still: true, ready: '.queued',
    queue: [{ cid: 'a', content: 'Check the dark theme too' }, { cid: 'b', content: LONG }] })
  try {
    await settled(page)
    const [first, last] = await page.evaluate(async () => {
      document.querySelector('.queued__hdr').click()
      while (document.querySelector('.queued__row')) await null
      const first = window.openChat.restingHeight()
      await new Promise(resolve => setTimeout(resolve, 100))
      return [first, window.openChat.restingHeight()]
    })
    assert.equal(first, last)
  } finally { await context.close() }
})

test('the jump to the latest message and the nudges stay on screen above open rows', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: LONG.repeat(4) }]
  const { context, page } = await open({ width: 390, height: 664, waits: 2, queue })
  try {
    for (const selector of ['.chat__wait-card .chat__wait-summary >> nth=-1', 'button.queued__toggle', '.chat__progress-rail button[aria-expanded]']) {
      await page.locator(selector).click()
      await settled(page)
    }
    const row = page.locator('button.queued__toggle')
    const { y } = await row.boundingBox()
    const top = () => page.locator('.chat__foot-handoffs').evaluate(el => el.getBoundingClientRect().top)
    const before = await top()
    await page.evaluate(() => window.openChat.nudge(true))
    // They rise a few pixels into place, which would hide one that rests too high.
    await settled(page)
    // The visible disc: only the arrow's touch target may reach past the top.
    const disc = await page.locator('.chat__jump-latest').evaluate(el => {
      const { top, height } = el.getBoundingClientRect()
      return top + (height - Number.parseFloat(getComputedStyle(el, '::before').height)) / 2
    })
    // The gap a full screen keeps; each open row may be up to half a pixel off (setLength).
    assert.ok(Math.abs(disc - 8) < 2, `the arrow starts ${disc}px from the top`)
    assert.equal((await row.boundingBox()).y, y)
    await page.evaluate(() => window.openChat.nudge(false))
    await page.waitForFunction(from => Math.abs(document.querySelector('.chat__foot-handoffs').getBoundingClientRect().top - from) < 1, before, { timeout: 5000 })
  } finally { await context.close() }
})

test('a chat out of sight with rows open is measured without an error, and fits when it is back', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 664, waits: 2 })
  try {
    await page.locator('.chat__wait-card .chat__wait-summary').last().click()
    await settled(page)
    const height = () => page.locator('.chat__waits').evaluate(list => list.offsetHeight)
    const before = await height()
    const hidden = await page.evaluate(() => {
      document.querySelector('.chat').style.display = 'none'
      return window.openChat.restingHeight()
    })
    assert.ok(!Number.isFinite(hidden), 'no height to publish')
    await page.evaluate(() => { document.querySelector('.chat').style.display = '' })
    assert.equal(await height(), before)
  } finally { await context.close() }
})
