// The quiet-turn suites' shared page helpers (ownerBlockQuiet*.test.js): each
// suite mounts its own shell (ownerMountHarness.js) with ownerBlockQuiet.fixture.jsx,
// so the suites run as separate files, in parallel, each well inside the
// per-file limit; together they once took over 200 s as one file.
import assert from 'node:assert/strict'

export const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]

// An opening chat is laid out but clipped away until it is shown, and sends
// focus back out until then (useKeyboardBarrier in ChatView.jsx). Playwright
// counts clipped rows as visible, so typing would land in the message box.
const SHOWN = '.chat__scroll:not([aria-hidden="true"])'

/** `withPage(viewport, mobile, query, run, preload)` for `shell`: a fresh
 * context at /shell/?chat=quiet<query>, once its owner block is shown. */
export function quietPages(shell) {
  return async function withPage(viewport, mobile, query, run, preload = null) {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
      if (preload) await page.addInitScript(preload)
      await page.goto(`${shell.origin}/shell/?chat=quiet${query}`)
      await page.waitForSelector(`${SHOWN} .owner-requests-row [data-request-id]`, { timeout: 60000 })
      return await run(page)
    } finally { await context.close() }
  }
}

export const live = page => page.locator(`${SHOWN} .owner-requests-row:not(.owner-requests-row--aside):visible [data-request-id]`)
/** A mark of an ask outside its card ("Asked for approval"): none is ever drawn. */
export const askedMark = page => page.locator('.owner-requests-row--aside:visible')
export const precedingReply = page => page.evaluate(() => {
  const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
    .find(node => node.checkVisibility({ checkVisibilityCSS: true }))
  if (!row) return null
  let previous = row.previousElementSibling
  while (previous && !previous.querySelector('.chat__text')) previous = previous.previousElementSibling
  return previous?.querySelector('.chat__text')?.textContent || null
})
/** From now on, every frame: the open block (which DOM node, what it asks) and
 * whether anything but its answer's footer line is drawn below it. */
export const watchBlock = page => page.evaluate(() => {
  const nodes = new Map()
  const seen = window.blockSeen = { frames: 0, changes: [] }
  const read = () => {
    if (window.blockSeen !== seen) return
    const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
      .find(node => node.checkVisibility({ checkVisibilityCSS: true }) && node.querySelector('[data-request-id]'))
    if (row && !nodes.has(row)) nodes.set(row, nodes.size + 1)
    const below = row?.nextElementSibling
    const state = row ? `${nodes.get(row)}:${[...row.querySelectorAll('[data-request-id]')].map(node => node.dataset.requestId).join(',')}${
      !below || (below.matches('.chat__reply--foot') && !below.nextElementSibling) ? '' : ':not last'}` : 'gone'
    seen.frames += 1
    if (seen.changes.at(-1) !== state) seen.changes.push(state)
    requestAnimationFrame(read)
  }
  read()
})
/** The block was drawn, then in no frame from the turn's start to its end, then drawn again asking `asks`. */
export async function assertBlockSteppedAside(page, asks = 'r-tone') {
  const seen = await page.evaluate(() => { const value = window.blockSeen; window.blockSeen = null; return value })
  assert.deepEqual(seen.changes.map(state => state.replace(/^\d+:/, '')), [asks, 'gone', asks])
}
/** The block was one element, last in the chat, asking `asks`, in every frame. */
export async function assertBlockStayed(page, asks = 'r-tone') {
  const seen = await page.evaluate(() => { const value = window.blockSeen; window.blockSeen = null; return value })
  assert.ok(seen.frames > 1, 'frames were read')
  assert.deepEqual(seen.changes, [].concat(asks).map(list => `1:${list}`))
}
