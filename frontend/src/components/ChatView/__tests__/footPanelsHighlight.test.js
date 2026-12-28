// The rows above the composer under a mouse (footPanels.fixture.jsx): one
// highlight for every row, edge to edge, and all of a lit Goal line opens it.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'
import { footPages, settled } from './footPanelsPage.js'

const shell = await mountedShell(() => 'footPanels.fixture.jsx', 'the mounted foot row highlight test')
const { skip } = shell
const open = footPages(shell)

// The colours drawn at these points, whatever layers make them.
async function drawn(page, points) {
  const png = (await page.screenshot()).toString('base64')
  return page.evaluate(async ({ png, points }) => {
    const image = new Image()
    image.src = `data:image/png;base64,${png}`
    await image.decode()
    const context = new OffscreenCanvas(image.width, image.height).getContext('2d')
    context.drawImage(image, 0, 0)
    return points.map(([x, y]) => [...context.getImageData(Math.round(x), Math.round(y), 1, 1).data].slice(0, 3).join())
  }, { png, points })
}

test('every row lights up the same way under a mouse, buttons included, up to the card edges', { skip }, async () => {
  const queue = [{ cid: 'a', content: 'Then check the phone' }, { cid: 'b', content: 'And publish it' }]
  const LIST = [
    ['Goal', '.chat__progress-step--clearable'],
    ['summary', '.chat__handoff-summary'],
    ['one helper', '.chat__helper-list .chat__subagent--openable'],
    ['wait', '.chat__wait-line'],
    ['queue', '.queued__bar'],
    ['queued message', '.queued__row'],
  ]
  // An open wait's line is pinned over its details.
  const PINNED = [['open wait', '.chat__wait-line']]
  // With "View recovery" beside its line, the whole card is the row.
  const RECOVERY = [['wait with an action', '.chat__wait-line']]
  const SHOWN = [
    [{ helpers: 2, waits: 2, queue, ready: '.chat__handoff-summary button' }, '.chat__handoff-summary button', LIST],
    [{ waits: 1 }, '.chat__wait-summary', PINNED],
    [{ recovery: true }, null, RECOVERY],
    [{ recovery: true }, '.chat__wait-summary', RECOVERY],
  ]
  for (const width of [1280, 390]) for (const card of ['rgb(20, 20, 20)', 'rgb(60, 60, 60)']) {
    const fills = []
    for (const [holds, opener, rows] of SHOWN) {
      const { context, page } = await open({ width, height: 700, ...holds })
      try {
        if (opener) await page.locator(opener).first().click()
        await page.evaluate(fill => {
          for (const el of document.querySelectorAll('.chat__progress-rail, .chat__wait-card, .queued')) el.style.backgroundColor = fill
        }, card)
        await settled(page)
        for (const [name, selector] of rows) {
          const row = page.locator(selector).first()
          const box = await row.boundingBox()
          const middle = box.y + box.height / 2
          // Just inside the row at either end, clear of text and buttons.
          const ends = [[box.x + 2, middle], [box.x + box.width - 2, middle]]
          await page.mouse.move(5, 5)
          await settled(page)
          const [rest] = await drawn(page, ends)
          for (const [on, x] of [['text', box.x + 60], ['end', box.x + box.width - 16]]) {
            await page.mouse.move(x, middle)
            await settled(page)
            const lit = await drawn(page, ends)
            const where = `${name}, pointer on its ${on}, ${width}px`
            assert.equal(lit[0], lit[1], `${where}: one fill from end to end`)
            assert.notEqual(lit[0], rest, `${where}: visibly lit`)
            fills.push(Number(lit[0].split(',')[0]))
          }
          // A helper's row sits inset in its card.
          if (!['one helper', 'wait with an action'].includes(name)) assert.deepEqual(await row.evaluate(el => {
            const line = el.getBoundingClientRect()
            const around = el.closest('.chat__progress-rail, .chat__wait-card, .queued').getBoundingClientRect()
            const border = el.classList.contains('chat__wait-card') ? 1 : 0
            return [Math.round(line.left - around.left) + border, Math.round(around.right - line.right) + border]
          }), [1, 1], `${name} at ${width}px reaches its card's border on both sides`)
        }
      } finally { await context.close() }
    }
    // One step apart is rounding between two ways of laying the same wash.
    assert.ok(Math.max(...fills) - Math.min(...fills) <= 1, `all rows wear one highlight: ${fills.join(' ')}`)
  }
})

test('an open row with a tint of its own lights up too: a queued message, and a helper', { skip }, async () => {
  const long = { cid: 'a', content: 'Then check the phone, both ways up. '.repeat(12) }
  const queue = [long, { cid: 'b', content: 'And publish it' }]
  const MESSAGE = ['.queued__toggle', '.queued__row:has(> .chat__foot-rise)', '.queued__row:has(> .chat__foot-rise) > .queued__line']
  const HELPER = '.chat__helper-list .chat__subagent--openable'
  const SHOWN = [
    ['message in the list', { queue, ready: '.queued__row' }, ...MESSAGE],
    ['message alone', { queue: [long], ready: '.queued__row' }, ...MESSAGE],
    ['message being edited', { queue, ready: '.queued__row', edited: true }, ...MESSAGE],
    ['helper', { helpers: 2, helperChats: true, ready: '.chat__handoff-summary button' }, HELPER, `${HELPER}[aria-expanded="true"]`, `${HELPER}[aria-expanded="true"]`],
  ]
  for (const width of [1280, 390]) for (const [name, { edited, ...holds }, opener, row, lineOf] of SHOWN) {
    const { context, page } = await open({ width, height: 700, ...holds })
    try {
      if (edited) await page.evaluate(() => window.openChat.edit('a'))
      if (holds.helpers) await page.locator(holds.ready).first().click()
      await settled(page)
      await page.locator(opener).first().click()
      await settled(page)
      const box = await page.locator(row).boundingBox()
      const line = await page.locator(lineOf).boundingBox()
      // The top of the row, then its line; clear of text, buttons and the edit mark.
      const points = [box.y + 6, line.y + line.height / 2].flatMap(y => [[box.x + 4, y], [box.x + box.width - 3, y]])
      await page.mouse.move(5, 5)
      await settled(page)
      const red = async () => (await drawn(page, points)).map(colour => Number(colour.split(',')[0]))
      const rest = Math.max(...await red())
      for (const y of [box.y + 8, line.y + line.height / 2]) {
        await page.mouse.move(box.x + 60, y)
        await settled(page)
        const lit = await red()
        // One step apart is rounding, as above.
        assert.ok(Math.max(...lit) - Math.min(...lit) <= 1, `${name}, ${width}px: one fill over the whole row (${lit.join(' ')})`)
        assert.ok(Math.min(...lit) - rest > 3, `${name}, ${width}px: visibly lit (${rest} to ${lit.join(' ')})`)
      }
    } finally { await context.close() }
  }
})

test('a click anywhere on the lit Goal line opens it, and the line keeps clear of a build step below', { skip }, async () => {
  for (const width of [1280, 390]) for (const steps of [false, true]) {
    const { context, page } = await open({ width, height: 700, steps, ready: '.chat__progress-step--clearable' })
    try {
      const line = page.locator('.chat__progress-step--clearable')
      const toggle = line.locator('button[aria-expanded]')
      await settled(page)
      for (const [edge, at] of [['top', box => [box.x + 80, box.y + 1]], ['bottom', box => [box.x + 80, box.y + box.height - 2]], ['left', box => [box.x + 2, box.y + box.height / 2]]]) {
        const before = await toggle.getAttribute('aria-expanded')
        await page.mouse.click(...at(await line.boundingBox()))
        await settled(page)
        assert.notEqual(await toggle.getAttribute('aria-expanded'), before, `${edge} edge at ${width}px${steps ? ' above a step' : ''}`)
      }
      if (steps) {
        const [lineBox, step] = [await line.boundingBox(), await page.locator('.chat__progress-step').last().boundingBox()]
        assert.ok(step.y - (lineBox.y + lineBox.height) >= 2, 'the lit line leaves space above the step')
      }
    } finally { await context.close() }
  }
})
