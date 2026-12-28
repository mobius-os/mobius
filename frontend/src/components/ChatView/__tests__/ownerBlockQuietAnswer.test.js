// Mounted shell contract for open owner requests across running and finished replies:
// where the block and its answer sit, across tabs, reloads and older windows.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'
import { SIZES, quietPages, live, trace, precedingReply, blurBlock, traceHeaders } from './ownerBlockQuietPage.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted quiet-turn answer test')
const { skip } = shell
const withPage = quietPages(shell)

test('a parked reply takes the block, which stays at the bottom (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&parked=1', async page => {
    assert.equal(await live(page).count(), 1)
    assert.match(await precedingReply(page), /^Parked partway/)
  })
})

test('after a run failed before replying the block ends the conversation, below the owner\'s message (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&failedStart=1', async page => {
    assert.equal(await live(page).count(), 1)
    assert.equal(await page.evaluate(() => {
      const block = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
        .find(node => node.checkVisibility({ checkVisibilityCSS: true }))
      const owner = [...document.querySelectorAll('.chat__msg--user')]
        .find(node => node.textContent.includes('Also add the migration notes.'))
      return Boolean(block && owner && (owner.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING))
    }), true)
  })
})

test('a second tab derives the same latest block and one original mark (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const first = await context.newPage()
    await first.goto(`${shell.origin}/shell/?chat=quiet&ended=2`)
    await live(first).first().waitFor()
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Shared draft')
    await first.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Shared draft'))
    const second = await context.newPage()
    await second.goto(`${shell.origin}/shell/?chat=quiet&ended=2`)
    await live(second).first().waitFor()
    assert.match(await precedingReply(first), /^Helper 2 reported/)
    assert.match(await precedingReply(second), /^Helper 2 reported/)
    assert.equal(await traceHeaders(first), 1)
    assert.equal(await traceHeaders(second), 1)
    assert.equal(await second.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Shared draft')
  } finally { await context.close() }
})

test('picks, typed text and completed answer files survive a run and reload (desktop)', { skip }, async () => {
  const draftKey = 'qa-draft:quiet:owner-requests'
  await withPage(SIZES[1][1], false, '&mixed=1', async page => {
    const saved = () => page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
    await saved().first().waitFor()
    assert.equal(await saved().locator('[data-request-id="r-tone"] [role="radio"][aria-checked="true"]').count(), 1)
    assert.equal(await saved().locator('[data-request-id="r-publish"] textarea').inputValue(), 'Keep this text')
    assert.match(await saved().locator('[data-request-id="r-publish"]').textContent(), /PDFbrief/)
    await page.evaluate(() => window.turn.start())
    await trace(page).first().waitFor()
    assert.equal(await saved().count(), 0)
    await page.evaluate(() => window.turn.end())
    await saved().first().waitFor()
    await page.goto(`${shell.origin}/shell/?chat=quiet&mixed=1&ended=1`)
    await saved().first().waitFor()
    assert.equal(await saved().locator('[data-request-id="r-tone"] [role="radio"][aria-checked="true"]').count(), 1)
    assert.equal(await saved().locator('[data-request-id="r-publish"] textarea').inputValue(), 'Keep this text')
    assert.match(await saved().locator('[data-request-id="r-publish"]').textContent(), /PDFbrief/)
    assert.equal(JSON.parse(await page.evaluate(key => localStorage.getItem(key), draftKey))?.files?.[0]?.name, 'brief.pdf')
  }, () => {
    const key = 'qa-draft:quiet:owner-requests'
    if (localStorage.getItem(key)) return
    localStorage.setItem(key, JSON.stringify({ version: 1,
      drafts: {
        'r-tone': { revision: 1, text: '', selected: ['0'] },
        'r-publish': { revision: 1, text: 'Keep this text', selected: [] },
      },
      files: [{ name: 'brief.pdf', size: 5, mime_type: 'application/pdf', group: 'r-publish', status: 'done' }],
    }))
  })
})

test('a later question joins a pinned block, then grace moves both to the latest reply (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.clock.install()
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible [data-request-id="r-tone"] textarea')
    await textarea.focus()
    await textarea.fill('Keep this draft')
    const original = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => { window.turn.start(); window.turn.text('Helper finished. '); window.turn.ask(); window.turn.end() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id="r-publish"]'))
    assert.equal(await original.evaluate(el => el.isConnected && el.contains(document.activeElement)), true)
    assert.match(await precedingReply(page), /^The notes are drafted/)
    assert.equal(await textarea.inputValue(), 'Keep this draft')
    await blurBlock(page)
    await page.clock.fastForward(30001)
    await page.waitForFunction(() => [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
      .some(row => row.previousElementSibling?.textContent?.includes('Helper finished.')))
    assert.match(await precedingReply(page), /^Helper finished/)
    assert.equal(await textarea.inputValue(), 'Keep this draft')
    assert.equal(await trace(page).count(), 1, 'only the older question leaves a mark at its asking reply')
  })
})

test('a revised question keeps a focused draft but requires an edit before Submit (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Casual')
    const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => { window.turn.start(); window.turn.revise(); window.turn.text('Revision settled. '); window.turn.end() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row .owner-requests__tag')?.textContent === 'Updated')
    assert.equal(await row.evaluate(el => el.isConnected && el.contains(document.activeElement)), true)
    assert.equal(await textarea.inputValue(), 'Casual')
    assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').isDisabled(), true)
    await textarea.fill('Casual for customers')
    assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').isEnabled(), true)
  })
})

const recordReply = page => page.evaluate(() => {
  const record = [...document.querySelectorAll('.owner-requests-record')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
  let before = record?.previousElementSibling
  while (before && !before.querySelector('.chat__text')) before = before.previousElementSibling
  return before?.querySelector('.chat__text')?.textContent || null
})

test('answer at latest reply B stays at B after reload and in a second tab (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const first = await context.newPage()
    await first.goto(`${shell.origin}/shell/?chat=quiet&ended=1&persist=1`)
    await live(first).first().waitFor()
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Plain')
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await first.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    assert.equal(await first.evaluate(() => JSON.parse(localStorage.getItem('quiet-fixture-state')).messages.at(-1).owner_block_run_id), 'helper-activity-1')
    await first.goto(`${shell.origin}/shell/?chat=quiet&ended=1&persist=1`)
    await first.locator('.owner-requests-record:visible').waitFor()
    assert.match(await recordReply(first), /^Helper 1 reported/)
    const second = await context.newPage()
    await second.goto(`${shell.origin}/shell/?chat=quiet&ended=1&persist=1`)
    await second.locator('.owner-requests-record:visible').waitFor()
    assert.match(await recordReply(second), /^Helper 1 reported/)
  } finally { await context.close() }
})

// The answer's commit publishes before its 202, as the server does, and the
// shell's runtime read it prompts carries the new list without the record.
// The answered question stays the origin mark's source until its record
// lands (closedAwaitingRecord); without it the mark had neither source for a
// frame and returned lower as the view moved by as much.
test('the answered question’s origin mark stays fixed from Submit at B through first text (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&persist=1', async page => {
    // The chat's scroller, whether the block or the record that replaces it is drawn.
    const positions = () => page.evaluate(() => {
      const scroller = document.querySelector('.owner-requests-row--aside')?.closest('.chat__scroll')
      const mark = document.querySelector('.owner-requests-row--aside')
      return { count: document.querySelectorAll('.owner-requests-row--aside').length,
        markTop: mark && scroller ? Math.round(mark.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
        scrollTop: scroller?.scrollTop ?? null }
    })
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Plain')
    const before = await positions()
    assert.equal(before.count, 1)
    await shot(page, 'held-origin-before-desktop.png')
    await page.evaluate(() => {
      window.heldOriginFrames = []
      window.heldOriginSampling = true
      const sample = () => {
        if (!window.heldOriginSampling) return
        const scroller = document.querySelector('.owner-requests-row--aside')?.closest('.chat__scroll')
        const mark = document.querySelector('.owner-requests-row--aside')
        window.heldOriginFrames.push({ count: document.querySelectorAll('.owner-requests-row--aside').length,
          markTop: mark && scroller ? Math.round(mark.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
          scrollTop: scroller?.scrollTop ?? null,
          // The reply's own text, from its first revealed letters (it reveals a few a frame).
          firstText: (latest => latest !== '' && (latest.startsWith('Answer') || 'Answer accepted.'.startsWith(latest)))(
            [...(scroller?.querySelectorAll('.chat__text') || [])].at(-1)?.textContent.trim() || '') })
        requestAnimationFrame(sample)
      }
      requestAnimationFrame(sample)
    })
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    assert.deepEqual(await positions(), before, 'acknowledgement keeps the origin mark and scroll in place')
    await shot(page, 'held-origin-thinking-desktop.png')
    await page.evaluate(() => window.turn.text('Answer accepted. '))
    await page.waitForFunction(() => document.body.textContent.includes('Answer accepted.'))
    await shot(page, 'held-origin-text-desktop.png')
    const frames = await page.evaluate(() => { window.heldOriginSampling = false; return window.heldOriginFrames })
    assert.ok(frames.some(frame => frame.firstText), 'the sampler reached first text')
    assert.ok(frames.filter(frame => !frame.firstText).every(frame => frame.count === before.count
      && frame.markTop === before.markTop && frame.scrollTop === before.scrollTop),
    `the mark and reader stay still in every frame before first text: ${frames.map(frame => `${frame.count}/${frame.markTop}/${frame.scrollTop}${frame.firstText ? 'X' : ''}`).join(' ')}`)
    assert.equal((await positions()).count, 1, 'first text still retains the original mark')
  })
})

// A finger or wheel scroll that stops a few pixels short of the bottom still
// reads the tail block. Its Submit keeps the hold through acceptance (nothing
// moves before the reply has text), then the reply the answer started is
// followed from its first text, so it never grows out of sight below.
test('a reader just above the bottom at the tail block follows the reply from its first text (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&persist=1', async page => {
    const view = () => page.evaluate(() => {
      const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
      return { scrollTop: Math.round(scroller.scrollTop),
        fromBottom: Math.round(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) }
    })
    const box = await page.locator('.chat__scroll:visible').boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.wheel(0, 5000)
    await settled(page)
    await page.mouse.wheel(0, -12)
    await settled(page)
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Plain')
    await settled(page)
    const before = await view()
    assert.ok(before.fromBottom > 4 && before.fromBottom < 60, `the reader rests just above the bottom: ${JSON.stringify(before)}`)
    await page.evaluate(() => {
      window.tailFrames = []
      window.tailSampling = true
      const sample = () => {
        if (!window.tailSampling) return
        const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
        // Any part of the reply's text counts: it reveals a few letters a frame.
        const latest = [...scroller.querySelectorAll('.chat__text')].at(-1)?.textContent.trim() || ''
        window.tailFrames.push({ scrollTop: Math.round(scroller.scrollTop),
          firstText: latest !== '' && (latest.startsWith('Answer') || 'Answer accepted.'.startsWith(latest)) })
        requestAnimationFrame(sample)
      }
      requestAnimationFrame(sample)
    })
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    await settled(page)
    assert.equal((await view()).scrollTop, before.scrollTop, 'acceptance adds no movement')
    await page.evaluate(() => window.turn.text('Answer accepted. '))
    await page.waitForFunction(() => document.body.textContent.includes('Answer accepted.'))
    const frames = await page.evaluate(() => { window.tailSampling = false; return window.tailFrames })
    assert.ok(frames.some(frame => frame.firstText), 'the sampler reached first text')
    assert.ok(frames.filter(frame => !frame.firstText).every(frame => frame.scrollTop === before.scrollTop),
      `the reader stays still in every frame before first text: ${frames.map(frame => `${frame.scrollTop}${frame.firstText ? 'X' : ''}`).join(' ')}`)
    for (let i = 1; i <= 6; i += 1) {
      await page.evaluate(n => window.turn.text(`Paragraph ${n} of the reply keeps the release notes plain, short and friendly for every reader. `.repeat(3) + '\n\n'), i)
    }
    await page.waitForFunction(() => document.body.textContent.includes('Paragraph 6 of the reply'))
    await settled(page)
    const after = await view()
    assert.ok(after.fromBottom <= 2, `the reply is followed to the physical bottom: ${JSON.stringify(after)}`)
    assert.ok(after.scrollTop > before.scrollTop, 'the view moved with the reply')
    assert.equal(await page.evaluate(() => {
      const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
      const reply = [...scroller.querySelectorAll('.chat__text')].find(node => node.textContent.includes('Paragraph 6 of the reply'))
      const foot = [...document.querySelectorAll('.chat__foot')].find(node => node.offsetParent)
      return !!reply && reply.getBoundingClientRect().bottom <= (foot?.getBoundingClientRect().top ?? scroller.getBoundingClientRect().bottom) + 2
    }), true, 'the latest text shows above the message box')
  })
})

test('answer while pinned at A stays at A after a later reply finishes (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&persist=1', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Plain')
    await page.evaluate(() => { window.turn.start(); window.turn.text('Later reply. '); window.turn.end() })
    assert.match(await precedingReply(page), /^The notes are drafted/)
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible .qcard__submit').click()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('quiet-fixture-state')).messages.at(-1).owner_block_run_id), 'a-ask')
    await page.goto(`${shell.origin}/shell/?chat=quiet&persist=1`)
    await page.locator('.owner-requests-record:visible').waitFor()
    assert.match(await recordReply(page), /^The notes are drafted/)
  })
})

test('prepending older saved history does not move or remount a focused block (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Keep the caret')
    await textarea.evaluate(el => el.setSelectionRange(4, 4))
    const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => { window.turn.prepend(); window.turn.start(); window.turn.text('Later reply. '); window.turn.end() })
    await page.waitForFunction(() => document.body.textContent.includes('Earlier answer.'))
    assert.equal(await row.evaluate(el => el.isConnected && el.contains(document.activeElement)), true)
    assert.deepEqual(await textarea.evaluate(el => [el.selectionStart, el.selectionEnd]), [4, 4])
    assert.match(await precedingReply(page), /^The notes are drafted/)
  })
})

test('open file chooser owns the pin through a later reply and thirty seconds (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.clock.install()
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
    await textarea.focus()
    await textarea.fill('Keep this draft')
    const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible').elementHandle()
    await page.evaluate(() => {
      const label = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) .qcard__attach')
      label.addEventListener('click', event => event.preventDefault(), { capture: true, once: true })
      label.click()
      document.activeElement?.blur()
    })
    await page.evaluate(() => window.turn.start())
    await page.waitForFunction(() => document.body.textContent.includes('Thinking'))
    await page.evaluate(() => { window.turn.text('Later reply. '); window.turn.end() })
    await page.waitForFunction(() => document.body.textContent.includes('Later reply.'))
    await page.clock.fastForward(31000)
    assert.equal(await row.evaluate(el => el.isConnected), true)
    assert.match(await precedingReply(page), /^The notes are drafted/)
    assert.equal(await page.evaluate(() => document.body.textContent.includes('Later reply.')), true)
    await page.evaluate(() => {
      document.querySelector('[data-owner-answer-files]').dispatchEvent(new Event('cancel'))
      document.activeElement?.blur()
      window.dispatchEvent(new Event('focus'))
    })
    await page.getByRole('textbox', { name: 'Message Möbius…' }).first().focus()
    await page.clock.runFor(2000)
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await page.clock.fastForward(31000)
    assert.match(await precedingReply(page), /^Later reply/)
  })
})

test('an older detached window does not show the open block at its false tail (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=quiet&detached=1&running=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    assert.equal(await live(page).count(), 0)
    assert.equal(await trace(page).count(), 0, 'the asking reply is outside this loaded window')
  } finally { await context.close() }
})

test('an idle older history window never offers the active block at its false tail (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=quiet&detached=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    assert.equal(await live(page).count(), 0)
    await shot(page, 'detached-idle-desktop.png')
  } finally { await context.close() }
})

test('a running detached window reentered after the run ends has no false-tail block (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=quiet&detached=1&running=1`)
    await page.getByRole('button', { name: 'Stop' }).waitFor()
    assert.equal(await live(page).count(), 0)
    await page.evaluate(() => window.turn.end())
    await page.goto(`${shell.origin}/shell/?chat=quiet&detached=1&ended=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    assert.equal(await live(page).count(), 0)
  } finally { await context.close() }
})
