// The rows above the composer (Goal, helpers, waits, queued messages) in
// Chromium with the real components and CSS (footPanels.fixture.jsx):
// each row opens upward and stays under the pointer that pressed it, so the
// same press closes it again. A list too tall for the foot scrolls above its
// row, which stays pinned and reachable. At phone and desktop widths, both themes.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'
import { LONG, footPages, settled } from './footPanelsPage.js'

const shell = await mountedShell(() => 'footPanels.fixture.jsx', 'the mounted foot panels test')
const { skip } = shell
const open = footPages(shell)

// Scroll the stack up so the open card's bottom has passed the stack's bottom
// by `past` px (its details then run under where its line would sit), and say
// what a press at the centre of `selector` reaches.
async function scrollAndProbe(page, selector, past = 40) {
  return page.evaluate(({ selector, past }) => {
    const stack = document.querySelector('.chat__foot .chat__waits')
    const card = document.querySelector('.chat__wait-card:has(> .chat__foot-rise)')
    stack.scrollTop += card.getBoundingClientRect().bottom - stack.getBoundingClientRect().bottom - past
    const target = document.querySelector(selector)
    const box = target.getBoundingClientRect()
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
    return {
      scrolled: stack.scrollTop,
      overflow: stack.scrollHeight - stack.clientHeight,
      stackBottom: stack.getBoundingClientRect().bottom,
      targetBottom: box.bottom,
      reaches: !!hit && target.contains(hit),
      hit: hit ? `${hit.tagName.toLowerCase()}.${String(hit.className)}` : null,
    }
  }, { selector, past })
}

const SIZES = [360, 390, 1280]
const THEMES = ['dark', 'light']

test('ungrouped stack: an open wait keeps its line pinned and reachable while its details scroll', { skip }, async () => {
  for (const width of SIZES) for (const theme of THEMES) {
    const { context, page } = await open({ width, theme, waits: 3 })
    try {
      assert.equal(await page.locator('.chat__handoff-summary').count(), 0, 'three waits stay ungrouped')
      await page.locator('.chat__wait-rows > .chat__wait-card .chat__wait-summary').last().click()
      await page.waitForSelector('.chat__wait-rows > .chat__wait-card:has(> .chat__foot-rise)')
      await settled(page)
      const probe = await scrollAndProbe(page, '.chat__wait-card:has(> .chat__foot-rise) > .chat__wait-line')
      const at = `${width}px ${theme}`
      assert.ok(probe.overflow > 0, `${at}: the stack scrolls`)
      assert.ok(Math.abs(probe.targetBottom - probe.stackBottom) <= 1, `${at}: the open line is pinned at the stack's bottom (${probe.targetBottom} vs ${probe.stackBottom})`)
      assert.ok(probe.reaches, `${at}: a press on the pinned line reaches it, not ${probe.hit}`)
    } finally { await context.close() }
  }
})

test('grouped list: the Handoffs summary stays pinned and its collapse control stays reachable', { skip }, async () => {
  for (const width of SIZES) for (const theme of THEMES) {
    const { context, page } = await open({ width, theme, waits: 4 })
    try {
      const summary = page.locator('.chat__handoff-summary .chat__wait-summary')
      if (await summary.getAttribute('aria-expanded') !== 'true') await summary.click()
      await page.waitForSelector('.chat__handoff-group .chat__wait-card')
      await page.locator('.chat__handoff-group .chat__wait-card .chat__wait-summary').first().click()
      await page.waitForSelector('.chat__handoff-group .chat__wait-card:has(> .chat__foot-rise)')
      await settled(page)
      const probe = await scrollAndProbe(page, '.chat__handoff-summary .chat__wait-summary')
      const at = `${width}px ${theme}`
      assert.ok(probe.overflow > 0, `${at}: the stack scrolls`)
      assert.ok(Math.abs(probe.targetBottom - probe.stackBottom) <= 1, `${at}: the summary is pinned at the stack's bottom`)
      assert.ok(probe.reaches, `${at}: a press on the summary reaches it, not ${probe.hit}`)
      await summary.click()
      assert.equal(await summary.getAttribute('aria-expanded'), 'false', `${at}: the summary collapses the list`)
    } finally { await context.close() }
  }
})

test('every row opens upward and stays under the pointer, so the same press closes it', { skip }, async () => {
  const queue = [
    { cid: 'a', content: 'Check the dark theme too' }, { cid: 'b', content: LONG }, { cid: 'c', content: 'And the light one' },
  ]
  const WAIT = ['wait', '.chat__wait-rows > .chat__wait-card .chat__wait-summary']
  const SETUPS = [
    { stack: { waits: 2 }, rows: [WAIT] },
    { stack: { waits: 1, helpers: 12 }, rows: [
      ['Goal', '.chat__progress-rail .chat__progress-step--button'],
      ['helpers', '.chat__handoff-summary button'],
      ['queued message', 'button.queued__toggle'],
    ] },
  ]
  for (const width of [390, 1280]) for (const { stack, rows } of SETUPS) {
    const { context, page } = await open({ width, height: 780, ...stack, queue })
    try {
      await settled(page)
      const resting = () => page.evaluate(() => window.openChat.restingHeight())
      const top = () => page.locator('.chat__foot-handoffs').evaluate(el => el.getBoundingClientRect().top)
      for (const [name, selector] of rows) {
        const row = page.locator(selector).first()
        const box = await row.boundingBox()
        const closedTop = await top()
        const reserved = await resting()
        const press = () => page.mouse.click(box.x + box.width / 2, box.y + box.height / 2)
        await press()
        assert.equal((await row.boundingBox()).y, box.y, `${name} at ${width}px stays put as it opens`)
        assert.equal(await resting(), reserved, `${name} draws over the chat as it opens`)
        await settled(page)
        assert.equal(await row.getAttribute('aria-expanded'), 'true', `${name} opens`)
        assert.equal((await row.boundingBox()).y, box.y, `${name} at ${width}px stays put once open`)
        assert.ok(await top() < closedTop - 20, `${name} opens upward`)
        assert.equal(await resting(), reserved, `${name} draws over the chat once open`)
        await press()
        await page.waitForFunction(from => document.querySelector('.chat__foot-handoffs').getBoundingClientRect().top === from, closedTop)
        assert.equal(await row.getAttribute('aria-expanded'), 'false', `the same press closes ${name}`)
      }
      const list = page.locator('.queued__hdr')
      const { y } = await list.boundingBox()
      await list.click()
      await page.waitForFunction(() => !document.querySelector('.queued__row'))
      assert.equal((await list.boundingBox()).y, y, 'closing the queue leaves its line in place')
    } finally { await context.close() }
  }
})

// The chat reserves this much below its last message (useScrollMode).
test('the chat keeps the same room whatever is open, and gives the queue its own', { skip }, async () => {
  const queue = [{ cid: 'a', content: LONG }, { cid: 'b', content: 'And the light one' }]
  for (const [height, waits, helpers] of [[360, 4, 0], [780, 4, 0], [780, 0, 1]]) {
    const { context, page } = await open({ width: 390, height, waits, helpers, queue })
    try {
      const resting = () => page.evaluate(() => window.openChat.restingHeight())
      const reserved = await resting()
      assert.equal(reserved, await page.locator('.chat__foot').evaluate(foot => foot.offsetHeight), 'closed, it is the foot itself')
      for (const selector of [
        '.chat__progress-rail button[aria-expanded]', '.chat__handoff-summary button',
        '.chat__handoff-group .chat__wait-summary', '.chat__wait-command-toggle', 'button.queued__toggle',
      ]) {
        const row = page.locator(selector).first()
        if (helpers && !await row.count()) continue // one helper has no waits to open
        await row.click()
        await settled(page)
        assert.equal(await resting(), reserved, `${selector} open too, in a ${height}px window`)
      }
      await page.locator('.queued__hdr').click()
      await page.waitForFunction(() => !document.querySelector('.queued__row'))
      assert.ok(await resting() < reserved - 60, 'a closed queue gives its room back to the chat')
    } finally { await context.close() }
  }
})

// Chrome's scroll anchoring would hold the top of a scrolled list instead.
test('in a full list, scrolled or not, an opened row stays put and shows what it opened', { skip }, async () => {
  const queue = Array.from({ length: 14 }, (_, i) => ({ cid: `q${i}`, content: `${i + 1}. ${LONG}` }))
  const LISTS = [
    [{ waits: 9 }, '.chat__waits', '.chat__wait-summary'],
    [{ queue, ready: '.queued' }, '.queued__items', '.queued__toggle'],
  ]
  for (const width of [390, 1280]) for (const [holds, list, rows] of LISTS) for (const past of [0, 80]) {
    const { context, page } = await open({ width, height: 780, ...holds })
    try {
      if (holds.waits) {
        const summary = page.locator('.chat__handoff-summary button')
        if (await summary.count() && await summary.getAttribute('aria-expanded') === 'false') await summary.click()
      }
      await settled(page)
      const resting = () => page.evaluate(() => window.openChat.restingHeight())
      const listTop = () => page.locator(list).evaluate(el => el.getBoundingClientRect().top)
      await page.locator(list).evaluate((el, by) => { el.scrollTop = -by }, past)
      const [closedTop, reserved] = [await listTop(), await resting()]
      // The topmost row that is whole: what it opens has the least room.
      const row = page.locator(rows).nth(await page.evaluate(([l, r]) => {
        const top = document.querySelector(l).getBoundingClientRect().top
        return [...document.querySelectorAll(r)].findIndex(node => node.getBoundingClientRect().top >= top)
      }, [list, rows]))
      const box = await row.boundingBox()
      const at = `${list} at ${width}px, scrolled ${past}px`
      const press = () => page.mouse.click(box.x + box.width / 3, box.y + box.height / 2)
      await press()
      await settled(page)
      assert.equal(await row.getAttribute('aria-expanded'), 'true', at)
      assert.ok(Math.abs((await row.boundingBox()).y - box.y) < 1, `${at}: the row stays put`)
      const seen = await row.evaluate((node, l) => {
        const opened = node.closest('.queued__row, .chat__wait-card').querySelector('.chat__foot-rise').getBoundingClientRect()
        const { top } = document.querySelector(l).getBoundingClientRect()
        return Math.min(opened.height, opened.bottom - top)
      }, list)
      assert.ok(seen > 50, `${at}: shows what it opened (${seen}px)`)
      assert.equal(await resting(), reserved, `${at}: over the chat`)
      await press()
      await page.waitForFunction(([l, top]) => Math.abs(document.querySelector(l).getBoundingClientRect().top - top) < 1, [list, closedTop])
      assert.equal(await row.getAttribute('aria-expanded'), 'false', `${at}: the same press closes it`)
    } finally { await context.close() }
  }
})

test('opening a wait above an open one moves neither, and a closing line stays pinned', { skip }, async () => {
  for (const waits of [3, 9]) {
    const { context, page } = await open({ width: 390, height: 780, waits })
    try {
      const summary = page.locator('.chat__handoff-summary button')
      if (await summary.count() && await summary.getAttribute('aria-expanded') === 'false') await summary.click()
      await settled(page)
      const lines = page.locator('.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *)')
      const last = await lines.count() - 1
      const y = async index => Math.round((await lines.nth(index).boundingBox()).y)
      const lower = await y(last)
      await lines.nth(last).click()
      await settled(page)
      const upper = await y(last - 1)
      const box = await lines.nth(last - 1).boundingBox()
      const press = () => page.mouse.click(box.x + box.width / 3, box.y + box.height / 2)
      await press()
      await settled(page)
      assert.deepEqual([await y(last), await y(last - 1)], [lower, upper], `${waits} waits`)
      await press()
      await settled(page)
      assert.equal(await lines.nth(last - 1).getAttribute('aria-expanded'), 'false', 'the same press closes it')
    } finally { await context.close() }
  }
  const { context, page } = await open({ width: 390, height: 360, waits: 3 })
  try {
    await page.locator('.chat__wait-card .chat__wait-summary').last().click()
    await settled(page)
    const drop = await page.evaluate(async () => {
      const list = document.querySelector('.chat__waits')
      const line = [...document.querySelectorAll('.chat__wait-summary')].at(-1)
      list.scrollTop = -list.scrollHeight
      const past = () => line.getBoundingClientRect().bottom - list.getBoundingClientRect().bottom
      const before = past()
      line.click()
      let most = past()
      for (let i = 0; i < 6; i += 1) { await new Promise(requestAnimationFrame); most = Math.max(most, past()) }
      return { before, most }
    })
    assert.ok(drop.before <= 1 && drop.most <= 1, `a closing line stays in view (${JSON.stringify(drop)})`)
  } finally { await context.close() }
})

test('closing the lower of two open rows in a full, scrolled list keeps its line under the pointer', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 560, waits: 3 })
  try {
    const lines = page.locator('.chat__wait-card .chat__wait-summary')
    for (const [lower, upper] of [[2, 1], [2, 0], [1, 0]]) for (const share of [0.25, 0.75]) {
      for (const index of [lower, upper]) if (await lines.nth(index).getAttribute('aria-expanded') === 'false') await lines.nth(index).dispatchEvent('click')
      await settled(page)
      await page.locator('.chat__waits').evaluate((list, by) => { list.scrollTop = -(list.scrollHeight - list.clientHeight) * by }, share)
      const { y } = await lines.nth(lower).boundingBox()
      await lines.nth(lower).dispatchEvent('click')
      await page.waitForFunction(() => document.querySelectorAll('.chat__wait-card > .chat__foot-rise').length === 1)
      assert.ok(Math.abs((await lines.nth(lower).boundingBox()).y - y) <= 1, `rows ${lower} and ${upper} open, scrolled ${share}`)
      await lines.nth(upper).dispatchEvent('click')
      await page.waitForFunction(() => !document.querySelector('.chat__wait-card > .chat__foot-rise'))
    }
  } finally { await context.close() }
})

test('what a chat holds when it opens is already still; what arrives later eases in', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, waits: 1, helpers: 1, opening: true,
    queue: [{ cid: 'saved', content: 'Queued before this chat opened' }], ready: '[data-fixture="waiting"]' })
  try {
    // One evaluate, so no frame is drawn between mounting and showing.
    const result = await page.evaluate(() => {
      const moving = () => document.querySelector('.chat__foot').getAnimations({ subtree: true })
        .filter(a => a.playState === 'running').map(a => a.effect.target.classList[0])
      const { openChat } = window
      openChat.mount()
      const mounting = moving()
      openChat.show()
      const shown = moving()
      const goal = getComputedStyle(document.querySelector('.chat__progress-rail'))
      const rest = [goal.opacity, new DOMMatrix(goal.transform).isIdentity]
      openChat.queue([])
      openChat.queue([{ cid: 'new', content: 'Queued in the open chat' }])
      return { mounting, shown, rest, later: moving() }
    })
    for (const row of ['chat__progress-rail', 'queued']) assert.ok(result.mounting.includes(row), `${row} has an entrance`)
    for (const row of ['chat__progress-rail', 'queued']) assert.ok(!result.shown.includes(row), `${row} is at rest once the text shows`)
    assert.ok(result.shown.includes('composer-plus__icon-drop'), 'the icon for an app that changed plays in full')
    assert.deepEqual(result.rest, ['1', true])
    assert.ok(result.later.includes('queued'), 'a message queued later still eases in')
  } finally { await context.close() }
})

test('a row that needs the owner is one line, no taller than the rows around it', { skip }, async () => {
  for (const width of [1280, 390]) {
    const { context, page } = await open({ width, height: 700, waits: 1, recovery: true })
    try {
      await settled(page)
      const height = selector => page.locator(selector).first().evaluate(node => node.getBoundingClientRect().height)
      const action = await height('.chat__wait-card:has(> .chat__wait-action)')
      const plain = await height('.chat__wait-card:not(:has(> .chat__wait-action))')
      assert.ok(action <= plain + 1, `${width}px: ${action} beside ${plain}`)
    } finally { await context.close() }
  }
})
