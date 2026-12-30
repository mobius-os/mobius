// The block-submit suites' shared page helpers (ownerBlockSubmit*.test.js): each
// suite mounts its own shell (ownerMountHarness.js) with ownerBlockSubmit.fixture.jsx,
// so the suites run as separate files, in parallel, each well inside the
// per-file limit; together they once took about 165 s as one file on an idle
// machine, and about 300 s with three copies on two cores.
import assert from 'node:assert/strict'
import { settled } from './ownerMountHarness.js'

export const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1280, height: 900 }, false]]
// The owner's phone and desktop sizes.
export const OWNER_SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]

/** `openAndAnswer(page, query, options)` for `shell`: open the chat at its bottom and
 * answer the block (every entry, or only the approval). `follow` first scrolls up and
 * back down, so the reader follows the bottom as one who read the question there does. */
export function submitPages(shell) {
  return async function openAndAnswer(page, query, { every, follow = false, requireScroll = true }) {
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=asks&${query}`)
    await page.waitForSelector('.owner-requests-row .qcard__submit', { timeout: 60000 })
    // The open settles (scroll restoration, the stream-open reconcile).
    if (requireScroll) await page.waitForFunction(() => {
      const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
      return scroller && scroller.scrollHeight > scroller.clientHeight
        && Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
    }, null, { timeout: 60000 })
    await settled(page)
    if (!requireScroll) await page.evaluate(() => {
      const scroller = document.querySelector('.owner-requests-row')?.closest('.chat__scroll')
      if (scroller) scroller.scrollTop = scroller.scrollHeight
    })
    if (follow) {
      const box = await page.locator('.chat__scroll:has(.owner-requests-row)').boundingBox()
      await page.mouse.move(box.x + box.width / 2, box.y + 200)
      await page.mouse.wheel(0, -300)
      await settled(page)
      await page.mouse.wheel(0, 3000)
      await settled(page)
    }
    const choose = label => page.evaluate(text => [...document.querySelectorAll('.owner-requests-row [role="radio"]')]
      .find(option => option.textContent.includes(text)).click(), label)
    await choose('Publish')
    if (every) {
      await choose('Plain and friendly')
      await page.locator('.owner-requests-row [data-request-id="r-title"] textarea').fill('Spring release')
      await page.evaluate(() => document.activeElement?.blur())
    }
    await settled(page)
    const atBottom = await page.evaluate(() => {
      const scroller = document.querySelector('.owner-requests-row').closest('.chat__scroll')
      return Math.abs(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) < 2
    })
    assert.ok(atBottom, 'the chat is at its bottom, the asking reply’s footer below the block')
    assert.ok(await page.locator('.owner-requests-row + .chat__reply--foot').count(), 'the footer follows the block')
  }
}

// The frame the answers became their record in (r-publish is one of them): Submit's press.
export const pressFrame = frames => frames.findIndex(frame => frame.record)
// Every frame from `from` (inclusive) to `to` (exclusive) has one value of `key`.
export const stillFrom = (frames, key, from, to = frames.length) => {
  const values = [...new Set(frames.slice(from, to).map(frame => frame[key]))]
  const runs = frames.slice(0, to).map(frame => `${frame[key]}/${frame.scrollTop}/${frame.bottomGap}/${frame.mode}`)
    .reduce((list, item) => (list.at(-1)?.[0] === item ? (list.at(-1)[1] += 1, list) : [...list, [item, 1]]), [])
    .map(([item, count]) => `${item}x${count}`).join(' ')
  assert.deepEqual(values, [frames[from][key]], `${key} stays still from frame ${from}: ${runs}`)
}

export const describeFrames = frames => frames.map(frame => `${frame.publishTop}/${frame.openTop}/${frame.scrollTop}/${frame.bottomGap}/${frame.mode}${frame.arrow ? 'A' : ''}${frame.record ? 'R' : ''}${frame.toneMark ? 'M' : ''}${frame.footer ? 'F' : ''}${frame.thinking ? 'T' : ''}${frame.text ? 'X' : ''}`)
  .reduce((runs, item) => (runs.at(-1)?.[0] === item ? (runs.at(-1)[1] += 1, runs) : [...runs, [item, 1]]), []).map(([item, n]) => `${item}x${n}`).join(' ')

/** Whether the running reply's latest words are above the message box. */
export const replyInView = page => page.evaluate(() => {
  const reply = [...document.querySelectorAll('.chat__reply')].findLast(node => node.textContent.includes('Publishing the notes now'))
  const foot = [...document.querySelectorAll('.chat__foot')].find(node => node.offsetParent)
  return !!reply && reply.getBoundingClientRect().bottom <= foot.getBoundingClientRect().top + 2
})
