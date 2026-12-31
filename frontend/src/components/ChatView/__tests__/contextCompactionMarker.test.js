// Compacting takes the agent many seconds with nothing else to show, so the
// chat says it is still at work from the moment it starts until its next step:
// "Compacting context…", then "Context compacted · Thinking…". The real App
// runs in Chromium over an in-page fake backend (builderSwitchPin.fixture.jsx).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'builderSwitchPin.fixture.jsx', 'the mounted compaction marker test')
const { skip } = shell

test('a compaction shows live work until the next step arrives', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 1280, height: 800 } })
  try {
    const page = await context.newPage()
    const chat = '[data-chat-surface="painted"][data-chat-id="pin"]'
    const marker = page.locator(`${chat} .chat__context-compaction`)
    const sweep = marker.locator('.chat__label-sweep')
    const send = event => page.evaluate(value => window.turn.event(value), event)
    await page.goto(`${shell.origin}/shell/?chat=pin`)
    await page.waitForSelector(`${chat} [data-key="a7"]`, { timeout: 60000 })
    await page.locator(`${chat} .chat__editor-content`).fill('Where should the new bed go?')
    await page.locator(`${chat} .chat__send`).click()
    await page.waitForFunction(() => window.turn.running)
    await settled(page)

    await send({ type: 'context_compacting', provider: 'claude', trigger: 'auto' })
    await page.locator(`${chat} [role="status"][aria-label="Compacting context…"]`).waitFor()
    assert.equal(await sweep.count(), 1, 'the label moves while it runs')
    assert.equal(await marker.locator('.chat__context-compaction-label').evaluate(node => getComputedStyle(node).fontSize), '11px',
      'at the size of the settled line, not of an activity row')
    // It works for as long as the agent does, so it may only fade: opacity is
    // drawn without the page's own thread, and text that never moves cannot
    // double (owner report, 2026-07-17).
    const slices = await sweep.locator('span').evaluateAll(nodes => {
      const { x, y, width, height } = nodes[0].closest('.chat__context-compaction-label').getBoundingClientRect()
      return nodes.map(node => {
        const box = node.getBoundingClientRect()
        const { offset, computedOffset, easing, composite, ...moved } = node.getAnimations()[0].effect.getKeyframes()[0]
        return {
          text: getComputedStyle(node, '::before').content,
          over: [box.x - x, box.y - y, box.width - width, box.height - height].every(gap => Math.abs(gap) < 0.1),
          animates: Object.keys(moved),
        }
      })
    })
    assert.ok(slices.length > 1)
    for (const slice of slices) assert.deepEqual(slice, { text: '"Compacting context…"', over: true, animates: ['opacity'] })
    const { y, height } = await marker.boundingBox()

    await send({ type: 'context_compacted', provider: 'claude' })
    await page.locator(`${chat} [role="status"][aria-label="Context compacted · Thinking…"]`).waitFor()
    assert.equal(await sweep.count(), 1, 'the turn still shows it is working')
    const after = await marker.boundingBox()
    assert.ok(Math.abs(after.y - y) < 1 && Math.abs(after.height - height) < 1, 'and nothing moves')

    await send({ type: 'text', content: 'By the gate, where the light is best.', text_item_id: 'after' })
    await page.getByText('By the gate, where the light is best.').waitFor()
    await page.locator(`${chat} [role="note"][aria-label="Context compacted"]`).waitFor()
    assert.equal(await sweep.count(), 0, 'the next step ends it')
    assert.equal(await marker.count(), 1, 'one marker throughout')
  } finally { await context.close() }
})
