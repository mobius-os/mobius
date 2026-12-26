// When a run ends, all of a reply's work folds into one block above the answer
// (foldFinishedReply), in the same real App as quietReplyLive.test.js:
// - the block takes the work, a row the reader opened included;
// - the answer keeps its place under it however many rows the reply spans;
// - opening it changes nothing but the space right under it;
// - a reader back in the work is left at the reply;
// - words copied from it are the words selected;
// - a search match inside it opens it.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'
import { SIZES, LINE, wheel, snapshot, near, line, ended, livePages } from './quietReplyLivePage.js'

const shell = await mountedShell(() => 'quietReply.fixture.jsx', 'the mounted finished quiet-reply test')
const { skip } = shell
const open = livePages(shell)

for (const viewport of SIZES) {
  test(`when it ends, all the work goes into one closed block, a row left open included (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'lead=1')
    const work = ['mostly wiring', 'Searched Memory', 'header reads its colours', 'Edited code', /View(ed|ing) an image/]
    const visible = async words => page.locator('.chat__reply').last().getByText(words).first().isVisible()
    try {
      const row = page.locator('.chat__reply .chat__activity-header:visible').filter({ hasText: /Edited code/ })
      await row.click()
      await settled(page)
      for (const words of work) assert.equal(await visible(words), true, `${words} shows while it runs`)
      await page.evaluate(() => window.finish())
      await ended(page)
      await settled(page)
      const after = await snapshot(page)
      assert.match(after.label, /^Worked for 2 min · 11 steps$/)
      assert.equal(after.blocks.length, 2, `the block's line and the answer: ${JSON.stringify(after.blocks)}`)
      assert.equal(await line(page).getAttribute('aria-expanded'), 'false')
      assert.equal(await line(page).evaluate(node => node === document.activeElement), true, "the block's line takes the folded row's focus")
      await line(page).click()
      await settled(page)
      for (const words of work) assert.equal(await visible(words), true, `${words} is inside`)
      assert.equal(await row.getAttribute('aria-expanded'), 'true', 'as the reader left it')
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`opening the block opens it right there and nowhere else (${viewport.width}px)`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport })
    try {
      // `middle=1`: text that stays on screen between the reply's steps.
      await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&middle=1`)
      await line(page).waitFor({ timeout: 60000 })
      await settled(page)
      const layout = () => page.evaluate(() => {
        const reply = [...document.querySelectorAll('.chat__reply')].findLast(node => node.checkVisibility())
        const body = reply.querySelector('.chat__reply-fold-body')
        const box = node => { const { top, bottom } = node.getBoundingClientRect(); return { top, bottom } }
        return {
          line: box(reply.querySelector('.chat__reply-fold')), body: body.hidden ? null : box(body),
          rest: [...reply.querySelectorAll('.chat__text')].filter(node => !body.contains(node)).map(box),
        }
      })
      const closed = await layout()
      assert.ok(closed.rest.length >= 2, 'text stays on both sides of the later steps')
      await line(page).click()
      await settled(page)
      const opened = await layout()
      assert.ok(near(opened.line.top, closed.line.top), 'the line holds')
      assert.ok(opened.body.top >= opened.line.bottom - 1 && opened.body.bottom <= opened.rest[0].top, 'all the work is right under it')
      const shift = opened.rest[0].top - closed.rest[0].top
      opened.rest.forEach((part, at) => assert.ok(near(part.top - closed.rest[at].top, shift), 'the rest moves down as one, unchanged'))
      await line(page).click()
      await settled(page)
      assert.deepEqual(await layout(), closed)
    } finally {
      await page.close()
    }
  })
}

test('a saved run inside the block reads its steps when opened, and stays open inside', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: SIZES[0] })
  const run = page.locator('.chat__reply .chat__activity-header:visible').filter({ hasText: /Edited code/ })
  try {
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&compact=1`)
    await line(page).waitFor({ timeout: 60000 })
    await settled(page)
    await line(page).click()
    await run.click()
    await settled(page)
    assert.equal(await run.getAttribute('aria-expanded'), 'true')
    await line(page).click()
    await settled(page)
    assert.equal(await run.count(), 0, 'it does not come out of the closed block')
    await line(page).click()
    await settled(page)
    assert.equal(await run.getAttribute('aria-expanded'), 'true')
  } finally {
    await page.close()
  }
})

for (const viewport of SIZES) {
  test(`the answer sits as close under the block when a helper's result split the reply (${viewport.width}px)`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport })
    const gap = async query => {
      await page.goto(`${shell.origin}/shell/?chat=quiet&state=done${query}`)
      await line(page).waitFor({ timeout: 60000 })
      await settled(page)
      const measured = () => page.evaluate(() => {
        const reply = [...document.querySelectorAll('.chat__reply')].findLast(node => node.checkVisibility())
        const answer = [...reply.querySelectorAll('.chat__text')].findLast(node => node.checkVisibility())
        return answer.getBoundingClientRect().top - reply.querySelector('.chat__reply-fold').getBoundingClientRect().bottom
      })
      const closed = await measured()
      await line(page).click()
      await settled(page)
      const opened = await measured()
      // The chat remembers an open block; the next page starts closed too.
      await line(page).click()
      await settled(page)
      return [closed, opened]
    }
    try {
      const whole = await gap('')
      const split = await gap('&cut=8&by=helper')
      whole.forEach((space, at) => assert.ok(near(split[at], space), `${at ? 'open' : 'closed'}: ${split[at]} against ${space}`))
    } finally {
      await page.close()
    }
  })
}

test('a picture a step made stays on screen when the step folds', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: SIZES[0] })
  try {
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&picture=1`)
    const files = page.locator('.chat__reply .chat__attachments:has(.chat__generated-image):visible')
    await files.waitFor({ timeout: 60000 })
    await settled(page)
    const gap = await files.evaluate(node => node.getBoundingClientRect().top
      - document.querySelector('.chat__reply-fold').getBoundingClientRect().bottom)
    assert.ok(gap >= 4 && gap <= 12, `gap ${gap}`)
    assert.equal(await files.evaluate(node => !!node.closest('.chat__reply-fold-body')), false)
  } finally {
    await page.close()
  }
})

for (const viewport of SIZES) {
  test(`reading back through the work when it folds, the reader is left at the reply, not lost (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'long=1')
    try {
      await wheel(page, 4000)
      await wheel(page, -viewport.height * 0.6)
      const before = await snapshot(page)
      assert.notEqual(before.mode, 'FOLLOW_BOTTOM')
      await page.evaluate(() => window.finish())
      await ended(page)
      await settled(page)
      const after = await snapshot(page)
      const answer = after.blocks.at(-1)
      assert.ok(answer.top > -40 && answer.top < after.height - 120, `the answer is in view (${answer.top})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`words copied from the opened block are the words selected (${viewport.width}px)`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport })
    try {
      await page.goto(`${shell.origin}/shell/?chat=quiet&state=done`)
      await line(page).waitFor({ timeout: 60000 })
      await settled(page)
      await line(page).click()
      await settled(page)
      // Copies from the start of `from` to the end of `to`, as a drag would.
      const copied = (from, to) => page.evaluate(([from, to]) => {
        const reply = [...document.querySelectorAll('.chat__reply')].findLast(node => node.checkVisibility())
        const block = words => [...reply.querySelectorAll('.chat__text')].find(node => node.textContent.includes(words))
        const range = document.createRange()
        range.setStart(block(from), 0)
        range.setEnd(block(to), block(to).childNodes.length)
        getSelection().removeAllRanges()
        getSelection().addRange(range)
        const data = new DataTransfer()
        const node = getSelection().getRangeAt(0).commonAncestorContainer
        ;(node.nodeType === 1 ? node : node.parentElement).dispatchEvent(new ClipboardEvent('copy', { clipboardData: data, bubbles: true, cancelable: true }))
        return data.getData('text/markdown')
      }, [from, to])
      assert.equal(await copied('mostly wiring', 'mostly wiring'), 'The app already uses theme colours, so this is mostly wiring. Adding the switch now.')
      assert.match(await copied('switch now sits', 'switch now sits'), /^Done\. A \*\*Dark mode\*\* switch/)
    } finally {
      await page.close()
    }
  })
}

for (const viewport of SIZES) {
  test(`a search match inside a folded note opens the block and is highlighted, in one move (${viewport.width}px)`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport })
    const errors = []
    page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
    try {
      await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&long=1`)
      await page.locator(LINE).first().waitFor({ timeout: 60000 })
      await settled(page)
      // A match the answer shows: nothing opens.
      await page.evaluate(() => window.reveal(['phone-width']))
      await settled(page)
      assert.equal(await page.locator(LINE).first().getAttribute('aria-expanded'), 'false', 'a visible match leaves the block closed')
      await wheel(page, -viewport.height * 3)
      // Record every scroll position the reader passes through from here.
      await page.evaluate(() => {
        const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
        window.scrollTrail = []
        scroller.addEventListener('scroll', () => window.scrollTrail.push(Math.round(scroller.scrollTop)))
      })
      await page.evaluate(() => window.reveal(['mostly wiring']))
      await page.locator(`${LINE}[aria-expanded="true"]`).first().waitFor({ timeout: 10000 })
      await settled(page)
      const shown = await page.evaluate(() => {
        const range = [...(CSS.highlights?.values() || [])].flatMap(highlight => [...highlight])[0]
        const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
        const box = range?.getBoundingClientRect()
        const view = scroller.getBoundingClientRect()
        return {
          text: range?.toString(), inView: !!box && box.top >= view.top && box.bottom <= view.bottom,
          inFold: !!range?.startContainer.parentElement.closest('.chat__reply-fold-body'),
          trail: window.scrollTrail,
        }
      })
      assert.equal(shown.text?.toLowerCase(), 'mostly wiring', 'the words are highlighted')
      assert.equal(shown.inFold, true, 'inside the opened block')
      assert.equal(shown.inView, true, 'and in view')
      // One move: the positions only ever go one way to the match.
      const steps = shown.trail.slice(1).map((top, i) => Math.sign(top - shown.trail[i])).filter(Boolean)
      assert.ok(steps.every(step => step === steps[0]), `the reader moves once (${JSON.stringify(shown.trail)})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}
