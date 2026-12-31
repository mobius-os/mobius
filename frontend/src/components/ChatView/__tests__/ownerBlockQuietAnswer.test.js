// Mounted shell contract for open owner requests across running and finished replies:
// where the block and its answer sit, across tabs, reloads and older windows.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'
import { SIZES, quietPages, live, askedMark, precedingReply, watchBlock, assertBlockStayed } from './ownerBlockQuietPage.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted quiet-turn answer test')
const { skip } = shell
const withPage = quietPages(shell)

test('a parked reply takes the block, which stays at the bottom (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&parked=1', async page => {
    assert.equal(await live(page).count(), 1)
    assert.match(await precedingReply(page), /^Parked partway/)
  })
})

for (const [device, viewport, mobile] of SIZES) {
  test(`a message waiting for a provider limit to reset leaves the open question to answer (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&onlyPublish=1&parked=limit', async page => {
      assert.equal(await live(page).count(), 1)
      const send = async (text, count) => {
        await page.locator('.chat__input:visible').click()
        await page.keyboard.type(text)
        await page.locator('.chat__send:visible').click()
        await page.waitForFunction(queued => window.queuedMessages?.length === queued, count)
        await settled(page)
      }
      // Nothing runs, so the approval never leaves, in any frame.
      await watchBlock(page)
      await send('Also check the links.', 1)
      await shot(page, `limit-queued-${device}.png`)
      await send('And the dates.', 2)
      await assertBlockStayed(page, 'r-publish')
      await page.locator('.owner-requests-row [data-request-id="r-publish"] [role="radio"]').first().click()
      await page.locator('.owner-requests-row .qcard__submit').click()
      await page.waitForSelector('.owner-requests-record')
      assert.equal(await live(page).count(), 0)
    })
  })
}

for (const [kind, device, viewport, mobile] of [
  ['storage', ...SIZES[0]], ['storage', ...SIZES[1]], ['memory', ...SIZES[1]], ['model_capacity', ...SIZES[1]],
]) {
  test(`a message queued before a ${kind} pause leaves the open question until the turn resumes (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, `&onlyPublish=1&parked=${kind}`, async page => {
      await page.waitForFunction(() => document.body.textContent.includes('Also check the links.'))
      await settled(page)
      assert.equal(await live(page).count(), 1)
      await shot(page, `${kind}-queued-${device}.png`)
      await page.evaluate(() => window.turn.start())
      await live(page).waitFor({ state: 'detached' })
    })
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`a message queued before a restart that needs Resume leaves the open question until the turn resumes (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&onlyPublish=1&parked=restart&manual=1', async page => {
      await page.waitForFunction(() => document.body.textContent.includes('Also check the links.'))
      await settled(page)
      assert.equal(await live(page).count(), 1)
      await shot(page, `restart-queued-${device}.png`)
      await page.evaluate(() => window.turn.start())
      await live(page).waitFor({ state: 'detached' })
    })
  })
}

test('a message queued before a restart that continues by itself keeps the open question aside (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=quiet&onlyPublish=1&parked=restart`)
    await page.waitForSelector('.chat__scroll:not([aria-hidden="true"])')
    // The one chat read brings the queued message and the open question.
    await page.waitForFunction(() => document.body.textContent.includes('Also check the links.'))
    await settled(page)
    assert.equal(await live(page).count(), 0)
  } finally { await context.close() }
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

test('a second tab derives the same latest block (desktop)', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: SIZES[1][1] })
  try {
    const first = await context.newPage()
    await first.goto(`${shell.origin}/shell/?chat=quiet&ended=2`)
    await live(first).first().waitFor()
    // The message box takes the focus as the chat opens; typing sooner lands there.
    await first.waitForFunction(() => document.activeElement?.closest('.chat__input'))
    await first.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Shared draft')
    await first.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Shared draft'))
    const second = await context.newPage()
    await second.goto(`${shell.origin}/shell/?chat=quiet&ended=2`)
    await live(second).first().waitFor()
    assert.match(await precedingReply(first), /^Helper 2 reported/)
    assert.match(await precedingReply(second), /^Helper 2 reported/)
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
    await page.waitForSelector('.chat__stop')
    await page.evaluate(() => window.turn.end())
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

test('a later question joins the block at the turn’s end, and the box being typed in stays (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible [data-request-id="r-tone"] textarea')
    await textarea.focus()
    await textarea.fill('Keep this draft')
    await watchBlock(page)
    await page.evaluate(() => { window.turn.start(); window.turn.text('Helper finished. '); window.turn.ask(); window.turn.end() })
    await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id="r-publish"]'))
    await settled(page)
    await assertBlockStayed(page, ['r-tone', 'r-tone,r-publish'])
    assert.equal(await textarea.evaluate(el => document.activeElement === el), true)
    assert.equal(await textarea.inputValue(), 'Keep this draft')
    assert.match(await precedingReply(page), /^Helper finished/)
    assert.equal(await askedMark(page).count(), 0, 'and neither leaves a mark at the reply that asked it')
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
// A mark of the ask once came and went in that gap, moving what is above.
test('from Submit at B through first text no mark of the ask is drawn and nothing above moves (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '&ended=1&persist=1', async page => {
    await page.locator('.owner-requests-row:visible textarea').fill('Plain')
    await settled(page)
    await page.evaluate(() => {
      window.askFrames = []
      const sample = () => {
        if (!window.askFrames) return
        const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
        const latest = [...scroller.querySelectorAll('.chat__text')].at(-1)?.textContent.trim() || ''
        const asked = [...scroller.querySelectorAll('.chat__text')].find(node => node.textContent.includes('The notes are drafted'))
        window.askFrames.push({ marks: document.querySelectorAll('.owner-requests-row--aside').length,
          scrollTop: scroller.scrollTop, askedTop: asked ? Math.round(asked.getBoundingClientRect().top) : null,
          // The reply's own text, from its first revealed letters (it reveals a few a frame).
          firstText: latest !== '' && (latest.startsWith('Answer') || 'Answer accepted.'.startsWith(latest)) })
        requestAnimationFrame(sample)
      }
      sample()
    })
    await page.locator('.owner-requests-row:visible .qcard__submit').click()
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 0)
    await settled(page)
    await page.evaluate(() => window.turn.text('Answer accepted. '))
    await page.waitForFunction(() => document.body.textContent.includes('Answer accepted.'))
    const frames = await page.evaluate(() => { const list = window.askFrames; window.askFrames = null; return list })
    assert.ok(frames.some(frame => frame.firstText), 'the sampler reached first text')
    assert.ok(frames.every(frame => frame.marks === 0), 'no mark in any frame')
    const still = frames.filter(frame => !frame.firstText).map(frame => `${frame.askedTop}/${frame.scrollTop}`)
    assert.deepEqual([...new Set(still)], [still[0]], 'the asking reply and the view stay still until the reply has text')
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
