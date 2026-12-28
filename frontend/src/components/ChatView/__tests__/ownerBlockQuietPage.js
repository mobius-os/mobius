// The quiet-turn suites' shared page helpers (ownerBlockQuiet*.test.js): each
// suite mounts its own shell (ownerMountHarness.js) with ownerBlockQuiet.fixture.jsx,
// so the suites run as separate files, in parallel, each well inside the
// per-file limit; together they once took over 200 s as one file.
import assert from 'node:assert/strict'

export const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]

/** `withPage(viewport, mobile, query, run, preload)` for `shell`: a fresh
 * context at /shell/?chat=quiet<query>, once its owner block is drawn. */
export function quietPages(shell) {
  return async function withPage(viewport, mobile, query, run, preload = null) {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
      if (preload) await page.addInitScript(preload)
      await page.goto(`${shell.origin}/shell/?chat=quiet${query}`)
      await page.waitForSelector('.owner-requests-row [data-request-id], .owner-requests-row--aside', { timeout: 60000 })
      return await run(page)
    } finally { await context.close() }
  }
}

export const live = page => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible [data-request-id]')
export const trace = page => page.locator('.owner-requests-row--aside:visible')
export const precedingReply = page => page.evaluate(() => {
  const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
    .find(node => node.checkVisibility({ checkVisibilityCSS: true }))
  if (!row) return null
  let previous = row.previousElementSibling
  while (previous && !previous.querySelector('.chat__text')) previous = previous.previousElementSibling
  return previous?.querySelector('.chat__text')?.textContent || null
})
// The block hears a blur on a zero-delay timer and only then arms its grace.
// Under the installed clock, run that timer before any jump: a jump that ran
// it would arm the grace from the jump's far side, so it would never expire.
export const blurBlock = async page => {
  await page.evaluate(() => document.activeElement.blur())
  await page.clock.runFor(1)
}
export async function assertFoldedHistory(page) {
  const row = trace(page)
  assert.equal(await row.locator('button').count(), 1, 'only a disclosure, no request actions')
  assert.equal(await row.locator('button.chat__tool-header').getAttribute('aria-expanded'), 'false')
  assert.equal(await row.locator('.owner-requests__trace-list').isVisible(), false)
}

// The labels on the question trace lines: every trace carries its own
// "Asked …" header with the question icon, even at a reply whose own ask
// step line already shows (bare lines read as stray text), and one question leaves one trace, so one label.
export const traceHeaders = page => page.evaluate(() => [...document.querySelectorAll('.owner-requests-row--aside .chat__tool-header')]
  .filter(header => header.checkVisibility({ checkVisibilityCSS: true })
    && /^Asked (a question|\d+ questions)$/.test(header.textContent.trim())
    && header.querySelector('.chat__tool-icon')).length)
