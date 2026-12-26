// The live quiet-reply suites' shared page helpers (quietReplyLive, quietReplyBlock):
// each suite mounts its own shell (mountedShellHarness.js) with
// quietReply.fixture.jsx, so the suites run as separate files, in parallel, each
// well inside the per-file limit; together they once took over 100 s as one
// file on an idle machine, and about 200 s with three copies on two cores.
import { settled } from './mountedShellHarness.js'

export const SIZES = [{ width: 1280, height: 900 }, { width: 426, height: 860 }]
// The shell can keep an earlier pane's copy of the chat; the visible one counts.
export const LINE = '.chat__reply-fold .chat__activity-header:visible'

/** `open(viewport, query)` for `shell`: a page at the live quiet chat, settled;
 * resolves to `{ page, errors }`. */
export function livePages(shell) {
  return async function open(viewport, query) {
    const page = await shell.browser.newPage({ viewport })
    const errors = []
    page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=live&${query}`)
    await page.waitForSelector('.chat__list .chat__reply:visible', { timeout: 60000 })
    await settled(page)
    return { page, errors }
  }
}

export async function wheel(page, deltaY) {
  const box = await page.locator('.chat__scroll:has(.chat__msg)').boundingBox()
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.wheel(0, deltaY)
  await page.waitForTimeout(400)
  await settled(page)
}

export async function next(page, half = false) {
  await page.evaluate(half => window.next(half), half)
  await page.waitForTimeout(120)
  await settled(page)
}

// The running reply's visible blocks, top to bottom, with where they sit.
export function snapshot(page) {
  return page.evaluate(() => {
    const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
    const scroller = list.closest('.chat__scroll')
    const top = node => node.getBoundingClientRect().top - scroller.getBoundingClientRect().top
    const reply = [...list.querySelectorAll('.chat__reply')].at(-1)
    const blocks = [...reply.querySelectorAll('.chat__tools, .chat__text')]
      .filter(node => node.checkVisibility() && !node.querySelector('.chat__tools') && node.getBoundingClientRect().height > 0)
      .map(node => ({ top: top(node), text: node.textContent.trim().slice(0, 40) }))
    const owner = [...list.querySelectorAll('.chat__msg--user')].find(node => node.textContent.includes('dark mode switch'))
    const tidy = [...list.querySelectorAll('.chat__msg--user')].find(node => node.textContent.includes('Tidy part 3'))
    return {
      blocks, owner: top(owner), tidy: tidy && top(tidy), mode: scroller.dataset.scrollMode,
      height: scroller.clientHeight, label: reply.querySelector('.chat__reply-fold .chat__activity-label-text')?.textContent ?? null,
    }
  })
}

export const near = (a, b) => Math.abs(a - b) <= 1

/** The finished reply's block line; `state` narrows it, as `[aria-expanded="true"]`. */
export const line = (page, state = '') => page.locator(`${LINE}${state}`).first()
export const ended = page => line(page).filter({ hasText: /^Worked for/ }).waitFor({ timeout: 30000 })
