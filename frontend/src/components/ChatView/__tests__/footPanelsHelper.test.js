// The rows above the composer (Goal, helpers, waits, queued messages) in
// Chromium with the real components and CSS (footPanels.fixture.jsx):
// a helper's conversation opens over the rows, moves none of them, and gives
// the focus back when it closes.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'
import { LONG, footPages, settled } from './footPanelsPage.js'

const shell = await mountedShell(() => 'footPanels.fixture.jsx', 'the mounted helper conversation test')
const { skip } = shell
const open = footPages(shell)

// A helper's conversation rises from the top edge of the card, whatever is open in it.
test('a helper conversation always has room, over the open rows, and moves nothing in the foot', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Short one' }, { cid: 'b', content: LONG }]
  const HELPER = '.chat__helper-list button.chat__subagent'
  const GOAL = '.chat__progress-rail button[aria-expanded]'
  const MESSAGE = 'button.queued__toggle'
  for (const [width, height, still] of [[390, 420], [390, 700], [390, 844], [1280, 800], [390, 844, true]]) {
    const { context, page } = await open({ width, height, still, waits: 2, helpers: 2, queue, helperChats: true })
    try {
      const at = `${width}x${height}${still ? ', reduced motion' : ''}`
      const press = async row => { await row.click(); await settled(page) }
      const waitRow = index => page.locator('.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *)').nth(index)
      const line = page.locator(HELPER).first()
      const fold = page.locator('.chat__handoff-summary button').first()
      if (await fold.getAttribute('aria-expanded') === 'false') await press(fold)
      const places = () => page.evaluate(() => [...document.querySelectorAll('.chat__foot button, .chat__foot .chat__waits, .chat__foot .queued__items')]
        .map(node => { const box = node.getBoundingClientRect(); return [box.top, box.height] }))
      const seen = () => page.evaluate(selector => {
        const panel = document.querySelector('.integrated-chat').getBoundingClientRect()
        const reaches = node => {
          const box = node.getBoundingClientRect()
          return node.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2))
        }
        const close = document.querySelector('.integrated-chat__close')
        return { height: panel.height, top: panel.top, row: reaches(document.querySelector(selector)), close: !!close && reaches(close),
          composer: reaches(document.querySelector('[data-composer]')), rest: window.openChat.restingHeight() }
      }, HELPER)
      const gone = () => page.waitForFunction(() => !document.querySelector('.integrated-chat-layer'))
      const rest = await page.evaluate(() => window.openChat.restingHeight())
      for (const opened of [[], [waitRow(1)], [waitRow(1), waitRow(0), page.locator(MESSAGE).first(), page.locator(GOAL)]]) {
        const when = `${at}, ${opened.length} open`
        for (const row of opened) await press(row)
        await line.scrollIntoViewIfNeeded()
        const before = await places()
        await line.click()
        // From the first frame on: no row moves for it.
        for (let frame = 0; frame < 12; frame += 1) {
          assert.deepEqual(await places(), before, `${when}: nothing in the foot moves`)
          await page.evaluate(() => new Promise(requestAnimationFrame))
        }
        await settled(page)
        const now = await seen()
        assert.ok(now.top >= 0 && now.height >= height * 0.2, `${when}: the conversation shows (${now.height}px)`)
        assert.ok(now.row || now.close, `${when}: what closes it is in view`)
        assert.ok(now.composer, `${when}: the message box stays in use`)
        assert.equal(now.rest, rest, `${when}: the chat keeps its room`)
        if (now.close) await page.locator('.integrated-chat__close').click()
        else await line.click()
        await gone()
        await settled(page)
        assert.deepEqual(await places(), before, `${when}: every row is where it was`)
      }
      // In a short pane the rows may reach its top edge.
      await page.locator('[data-composer]').click()
      await page.waitForFunction(() => !document.querySelector('.chat__foot-rise:not([data-reserved])'))
      // Another row opens in place of the conversation, not under it.
      await press(fold)
      if (height > 500) for (const row of [waitRow(1), page.locator(MESSAGE).first(), page.locator(GOAL)]) {
        await press(line)
        // Clear of the line pinned below the list, or the click would scroll it.
        await row.evaluate(node => node.scrollIntoView({ block: 'center' }))
        const { y } = await row.boundingBox()
        const covered = await page.evaluate(top => top < document.querySelector('.integrated-chat').getBoundingClientRect().bottom, y)
        if (covered) { // It is under the conversation, which closes first.
          await page.locator('.integrated-chat__close').click()
          await gone()
          continue
        }
        await row.click()
        await gone()
        await settled(page)
        assert.ok(Math.abs((await row.boundingBox()).y - y) <= 1, `${at}: the row tapped next stays put`)
        assert.equal(await row.getAttribute('aria-expanded'), 'true')
        await press(row)
      }
    } finally { await context.close() }
  }
})

test('a conversation opened from the keyboard over its own row takes the focus, and gives it back', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 700, waits: 2, helpers: 2, queue: [{ cid: 'b', content: LONG }], helperChats: true })
  try {
    const fold = page.locator('.chat__handoff-summary button').first()
    if (await fold.getAttribute('aria-expanded') === 'false') await fold.click()
    for (const row of ['.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *) >> nth=1', '.chat__wait-card .chat__wait-summary:not(.chat__handoff-summary *) >> nth=0', 'button.queued__toggle', '.chat__progress-rail button[aria-expanded]']) await page.locator(row).click()
    await settled(page)
    const helper = page.locator('.chat__helper-list button.chat__subagent').first()
    await helper.focus()
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => document.activeElement.matches('.integrated-chat__close'), null, { timeout: 5000 })
    await settled(page)
    const visible = await page.evaluate(() => {
      const box = document.activeElement.getBoundingClientRect()
      return document.activeElement.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2))
    })
    assert.ok(visible, 'what has the focus is in view')
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => !document.querySelector('.integrated-chat-layer'))
    assert.ok(await helper.evaluate(node => node === document.activeElement), 'its row has the focus again')
  } finally { await context.close() }
})

// The conversation's code downloads after the chat's first paint. Until it is
// here a tap waits for it, and the tap that closes the row takes that back.
test('a conversation tapped before its code arrived opens when it does, unless tapped again', { skip }, async () => {
  let arrive
  const arrived = new Promise(resolve => { arrive = resolve })
  const { context, page } = await open({ width: 390, height: 700, helpers: 2, ready: '.chat__handoff-summary button', helperChats: true,
    before: page => page.route(url => url.pathname.endsWith('/HelperPreview.jsx'), async route => { await arrived; await route.continue() }) })
  try {
    await page.locator('.chat__handoff-summary button').click()
    const rows = page.locator('.chat__helper-list button.chat__subagent')
    await rows.first().click()
    await rows.first().click()
    await rows.nth(1).click()
    await rows.nth(1).click()
    await page.evaluate(() => {
      window.opened = 0
      new MutationObserver(() => { if (document.querySelector('.integrated-chat')) window.opened += 1 })
        .observe(document.body, { childList: true, subtree: true })
    })
    arrive()
    await page.waitForFunction(() => performance.getEntriesByType('resource').some(entry => entry.name.includes('/IntegratedChatPanel.jsx')), null, { timeout: 20000 })
    await page.waitForTimeout(300)
    assert.equal(await page.evaluate(() => window.opened), 0, 'the tap that closed it was the last word')
    await rows.first().click()
    await page.waitForSelector('.integrated-chat')
  } finally { await context.close() }
})

test('a tap outside a helper conversation closes only the conversation', { skip }, async () => {
  const { context, page } = await open({ width: 390, height: 780, helpers: 2, waits: 1, helperChats: true })
  try {
    await settled(page)
    const list = page.locator('.chat__handoff-summary button')
    await list.click()
    await settled(page)
    await page.locator('.chat__helper-list button').first().click()
    await page.waitForSelector('.integrated-chat')
    await settled(page)
    await page.locator('[data-composer]').click()
    assert.equal(await page.locator('.integrated-chat').count(), 1, 'writing leaves the conversation open')
    await page.mouse.click(100, 20)
    await page.waitForFunction(() => !document.querySelector('.integrated-chat'))
    assert.equal(await list.getAttribute('aria-expanded'), 'true', 'its list stays open')
    await page.mouse.click(100, 20)
    await page.waitForFunction(() => !document.querySelector('.chat__foot-rise'))
  } finally { await context.close() }
})
