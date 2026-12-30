// The foot panel suites' shared page helpers (footPanels*.test.js): each suite
// mounts its own page (ownerMountHarness.js) with footPanels.fixture.jsx, so
// the suites run as separate files, in parallel, each well inside the per-file
// limit; as one file they came close to its 300 s on a hosted runner.

export const LONG = 'Also update the changelog, and say that the rows above the message box open upward now.\n\nThen tell me what is left.'

/** `open(options)` for `shell`: a fresh context showing the fixture that
 * `options` describe, once `ready` is drawn. Several queued messages start as
 * one line; the list is opened here unless `queueClosed`. Close the returned
 * `context`. */
export function footPages(shell) {
  return async function open({ width, height = 360, theme = 'dark', waits = 0, helpers = 0, objective = '', queue = [], opening = false, ready = '.chat__waits', still = false, helperChats = false, recovery = false, steps = false, touch = false, before = null, queueClosed = false }) {
    const context = await shell.browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1, hasTouch: touch, reducedMotion: still ? 'reduce' : 'no-preference' })
    const page = await context.newPage()
    if (helperChats) await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({ json: route.request().url().includes('/helpers/')
      ? { status: 'running', provider: 'claude', blocks: [{ type: 'text', content: 'Reading the current screens.' }] } : {} }))
    await before?.(page)
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?waits=${waits}&helpers=${helpers}&theme=${theme}&objective=${encodeURIComponent(objective)}${opening ? '&opening=1' : ''}&queue=${encodeURIComponent(JSON.stringify(queue))}${recovery ? '&recovery=1' : ''}${steps ? '&steps=1' : ''}`)
    if (queue.length > 1 && !queueClosed) {
      await page.locator('.queued__hdr').click({ timeout: 60000 })
      await page.waitForSelector('.queued__row')
      await settled(page)
      await page.mouse.move(0, 0)
    }
    await page.waitForSelector(ready, { timeout: 60000 })
    return { context, page }
  }
}

// Every movement in the foot has finished (a working helper's own never ends).
export const settled = page => page.evaluate(() => Promise.all(document.getAnimations()
  .filter(a => Number.isFinite(a.effect.getComputedTiming().endTime)).map(a => a.finished.catch(() => {}))))
