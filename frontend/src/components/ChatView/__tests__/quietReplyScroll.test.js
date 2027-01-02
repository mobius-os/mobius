// While the agent works, all its work shows; when it finishes, the work folds
// into one block above the answer (foldFinishedReply). That switch must not
// move the reader away from what they read. The
// real App and scroll controller run in Chromium over an in-page fake backend
// (quietReply.fixture.jsx): the reply streams up to its answer, then the run
// ends. On a desktop and a phone-sized window:
// - scrolled up to an earlier message: that message stays put;
// - a reply shorter than the screen, read at the tail: the owner's message
//   keeps its place at the top and the scroll position does not change (the
//   chat's reserved room below the latest exchange absorbs the fold, as it
//   absorbs any collapse);
// - following a reply taller than the screen: the reader stays at the tail.
//   The folded exchange now fits, so by the same rule it shows from the
//   owner's message down, with the answer in full view.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'quietReply.fixture.jsx', 'the mounted quiet-reply scroll test')
const { skip } = shell

const SIZES = [{ width: 1280, height: 900 }, { width: 426, height: 860 }]
const ANSWER = 'remembers your choice'

async function openLive(viewport, query = '') {
  const page = await shell.browser.newPage({ viewport })
  const errors = []
  page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
  await page.goto(`${shell.origin}/shell/?chat=quiet&state=live${query}`)
  await page.waitForSelector('.chat__list .chat__reply', { timeout: 60000 })
  await settled(page)
  await page.evaluate(() => window.answer())
  await page.waitForFunction(text => [...document.querySelectorAll('.chat__list')]
    .some(list => list.checkVisibility() && list.textContent.includes(text)), ANSWER, { timeout: 30000 })
  await settled(page)
  return { page, errors }
}

// A real reader gesture over the transcript, then its quiet edge.
async function wheel(page, deltaY) {
  const box = await page.locator('.chat__scroll:has(.chat__msg)').boundingBox()
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.wheel(0, deltaY)
  await page.waitForTimeout(400)
  await settled(page)
}

// Where the first prose or owner row containing `text` sits in the chat.
function measure(page, text) {
  return page.evaluate(text => {
    // The shell keeps an empty pane's list too; the chat is the one with rows.
    const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
    const scroller = list.closest('.chat__scroll')
    const target = [...list.querySelectorAll('.chat__text, .chat__msg--user')].find(node => node.textContent.includes(text))
    return {
      top: target ? target.getBoundingClientRect().top - scroller.getBoundingClientRect().top : null,
      scrollTop: scroller.scrollTop,
      mode: scroller.dataset.scrollMode,
      folded: !!list.querySelector('.chat__reply-fold'),
      progressShown: list.textContent.includes('mostly wiring'),
    }
  }, text)
}

async function finish(page) {
  await page.evaluate(() => window.finish())
  await page.waitForSelector('.chat__reply-fold', { timeout: 30000 })
  await settled(page)
}

const holds = (before, after, what) => assert.ok(Math.abs(after.top - before.top) <= 1,
  `${what} stays where the reader sees it (${before.top} -> ${after.top}, ${before.mode} -> ${after.mode})`)

for (const viewport of SIZES) {
  test(`following a long reply, the reader stays at the tail when the work folds (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await openLive(viewport, '&long=1')
    try {
      await wheel(page, 4000)
      const before = await measure(page, ANSWER)
      assert.equal(before.mode, 'FOLLOW_BOTTOM', 'the reader follows the tail')
      assert.equal(before.folded, false, 'nothing folds while the reply runs')
      assert.equal(before.progressShown, true, 'its work is on screen')
      await finish(page)
      const after = await measure(page, ANSWER)
      const owner = await measure(page, 'dark mode switch')
      assert.equal(after.progressShown, false, 'the work folds into the block')
      assert.equal(after.mode, 'FOLLOW_BOTTOM', 'the reader still follows the tail')
      assert.ok(Math.abs(owner.top - 4) <= 2, `the exchange shows from the owner's message (${owner.top})`)
      assert.ok(after.top > owner.top && after.top < viewport.height - 120, `the answer is in full view (${after.top})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`a short reply folds under the owner's message without moving it (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await openLive(viewport)
    try {
      await wheel(page, 4000)
      const before = await measure(page, 'dark mode switch')
      assert.equal(before.folded, false)
      await finish(page)
      const after = await measure(page, 'dark mode switch')
      assert.equal(after.folded, true)
      holds(before, after, "the owner's message")
      assert.ok(Math.abs(after.scrollTop - before.scrollTop) <= 1, `the scroll position holds (${before.scrollTop} -> ${after.scrollTop})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  // The helper result is a hidden interruption immediately before the answer.
  for (const [kind, query] of [['compact', '&compact=1'], ['split', '&by=helper&cut=36']]) {
    test(`scrolled up into the work, the visible answer holds through every frame of the fold (${viewport.width}px, ${kind})`, { skip }, async () => {
      const { page, errors } = await openLive(viewport, '&report=1&long=1' + query)
      try {
        await page.locator('.chat__reply').last().getByText('End of report.').waitFor()
        await settled(page)
        await wheel(page, 4000)
        const bottom = await measure(page, ANSWER)
        await wheel(page, bottom.top - 240)
        const before = await measure(page, ANSWER)
        assert.equal(before.mode, 'ANCHOR_AT')
        assert.ok(before.top > 100 && before.top < 350, `the answer starts below the work (${before.top})`)
        const rows = page.locator('.chat__reply:visible').last().locator('.chat__msg--assistant')
        if (kind === 'split') {
          assert.equal(await rows.count(), 2)
          assert.ok((await rows.first().boundingBox()).height > viewport.height)
          assert.ok((await rows.last().textContent()).includes(ANSWER))
        }
        await page.evaluate(text => {
          window.positions = []
          const tick = () => {
            // Sample after the layout observers, just before paint.
            new ResizeObserver((_, observer) => {
              observer.disconnect()
              const answer = [...document.querySelectorAll('.chat__text')].find(el => el.checkVisibility() && el.textContent.includes(text))
              window.positions.push(answer ? answer.getBoundingClientRect().top - answer.closest('.chat__scroll').getBoundingClientRect().top : null)
            }).observe(document.body)
            window.frame = requestAnimationFrame(tick)
          }
          tick()
        }, ANSWER)
        await finish(page)
        const positions = await page.evaluate(() => {
          cancelAnimationFrame(window.frame)
          return [...new Set(window.positions)]
        })
        const after = await measure(page, ANSWER)
        assert.equal(after.mode, 'ANCHOR_AT')
        assert.ok(positions.length && positions.every(y => y != null && Math.abs(y - before.top) <= 1), `answer positions: ${positions}`)
        holds(before, after, 'the answer')
        assert.deepEqual(errors, [])
      } finally {
        await page.close()
      }
    })
  }

  test(`scrolled up, an earlier message holds when the work folds (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await openLive(viewport, '&long=1')
    try {
      await wheel(page, -viewport.height * 2)
      const before = await measure(page, 'Tidy part 3')
      assert.ok(before.top != null && before.top > -200 && before.top < viewport.height, `the earlier message is in view (${before.top})`)
      assert.notEqual(before.mode, 'FOLLOW_BOTTOM', 'the reader has left the tail')
      await finish(page)
      const after = await measure(page, 'Tidy part 3')
      assert.equal(after.folded, true)
      holds(before, after, 'the message the reader was reading')
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

// A message sent mid-run leaves two parts of the reply, which fold together
// when the run ends.
for (const viewport of SIZES) {
  test(`two parts folding at once lose no reader (${viewport.width}px)`, { skip }, async () => {
    const query = '&long=1&cut=22'
    const following = await openLive(viewport, query)
    const back = await openLive(viewport, query)
    try {
      await wheel(following.page, 4000)
      assert.equal((await measure(following.page, ANSWER)).mode, 'FOLLOW_BOTTOM')
      for (const { page } of [following, back]) {
        assert.equal(await page.locator('.chat__reply-fold:visible').count(), 0, 'nothing has folded yet')
      }
      await finish(following.page)
      const answer = await measure(following.page, ANSWER)
      assert.equal(answer.mode, 'FOLLOW_BOTTOM', 'the reader still follows the tail')
      assert.ok(answer.top > 0 && answer.top < viewport.height - 120, `the answer is in full view (${answer.top})`)

      // Reading the message they sent, with folding work above and below it.
      const sent = back.page.locator('.chat__msg--user:visible', { hasText: 'Keep the switch small' })
      await wheel(back.page, 4000)
      const box = await sent.boundingBox()
      await wheel(back.page, box.y - viewport.height / 3)
      const before = await measure(back.page, 'Keep the switch small')
      assert.notEqual(before.mode, 'FOLLOW_BOTTOM', 'the reader has left the tail')
      await finish(back.page)
      const after = await measure(back.page, 'Keep the switch small')
      // The steps at the top of their view fold away, so what follows moves up.
      assert.ok(after.top >= 0 && after.top <= before.top + 1,
        `the message they were reading stays in view, no lower (${before.top} -> ${after.top})`)
      assert.deepEqual([...following.errors, ...back.errors], [])
    } finally {
      await following.page.close()
      await back.page.close()
    }
  })
}

for (const viewport of SIZES) {
  test(`opening and closing the block keeps its line in place, by keyboard (${viewport.width}px)`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport })
    const errors = []
    page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
    try {
      await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&long=1`)
      await page.waitForSelector('.chat__reply-fold', { timeout: 60000 })
      await settled(page)
      await wheel(page, -viewport.height / 3)
      const line = page.locator('.chat__reply-fold .chat__activity-header')
      const top = async () => (await line.boundingBox()).y
      // Focusing a line that is off screen brings it into view first.
      await line.focus()
      await settled(page)
      const before = await top()
      await page.keyboard.press('Enter')
      await page.waitForFunction(() => document.querySelector('.chat__reply-fold-body:not([hidden])'))
      await settled(page)
      assert.equal(await line.getAttribute('aria-expanded'), 'true')
      assert.ok(Math.abs(await top() - before) <= 1, `opening holds the line (${before} -> ${await top()})`)
      assert.equal(await page.evaluate(() => [...document.querySelectorAll('.chat__list')].some(list => list.textContent.includes('mostly wiring'))), true,
        'the progress message is reachable inside')
      await page.keyboard.press('Enter')
      await settled(page)
      assert.equal(await line.getAttribute('aria-expanded'), 'false')
      assert.ok(Math.abs(await top() - before) <= 1, `closing holds the line (${before} -> ${await top()})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}
