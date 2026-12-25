// Mounted shell contract for open owner requests across running and finished replies:
// a running turn, focus and blur grace, withdrawals.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'
import { SIZES, quietPages, live, trace, precedingReply, blurBlock, assertFoldedHistory, traceHeaders } from './ownerBlockQuietPage.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted quiet-turn block test')
const { skip } = shell
const withPage = quietPages(shell)

for (const [device, viewport, mobile] of SIZES) {
  test(`a blurred draft returns after a finished reply without blanking its text through the turn end's reads (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.clock.install()
      const textarea = page.locator('.owner-requests-row textarea')
      await textarea.fill('Deep blue')
      await page.evaluate(() => window.turn.start())
      await page.evaluate(() => window.turn.text('The long check completed. '))
      await page.waitForFunction(() => document.body.textContent.includes('The long check completed.'))
      await blurBlock(page)
      await page.clock.fastForward(30001)
      await page.waitForFunction(() => !document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)'))
      await page.evaluate(() => {
        window.finishFrames = []
        window.finishFramesOn = true
        const tick = () => {
          if (!window.finishFramesOn) return
          const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
          const block = list?.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
          const reply = [...(list?.querySelectorAll('.chat__reply') || [])]
            .find(node => node.textContent.includes('The long check completed.'))
          window.finishFrames.push({ text: !!reply, block: !!block,
            after: !!block && !!reply && !!(reply.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING) })
          requestAnimationFrame(tick)
        }
        tick()
        window.turn.end()
      })
      await page.clock.runFor(1300)
      await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) textarea'))
      const frames = await page.evaluate(() => { window.finishFramesOn = false; return window.finishFrames })
      assert.ok(frames.length > 1)
      assert.ok(frames.every(frame => frame.text), 'the finished reply never vanishes before the compact refetch')
      assert.ok(frames.filter(frame => frame.block).every(frame => frame.after), 'the reopened block is after the new reply from its first frame')
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside) textarea').inputValue(), 'Deep blue')
    })
  })

  test(`a partial answer folds its unanswered same-origin approval into its mark at once (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&mixed=1&persist=1', async page => {
      const row = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
      await row.locator('[data-request-id="r-tone"] textarea').fill('Plain')
      await row.locator('[data-request-id="r-tone"] textarea').evaluate(el => el.blur())
      // Every frame from the press: the approval is drawn in the block, or
      // its mark is, never neither and never both.
      await page.evaluate(() => {
        window.foldFrames = []
        const sample = () => {
          if (!window.foldFrames) return
          window.foldFrames.push({
            approval: !!document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id="r-publish"]'),
            mark: [...document.querySelectorAll('.owner-requests-row--aside')].some(node => node.textContent.includes('Publish')),
            record: !!document.querySelector('.owner-requests-record [data-request-id="r-tone"]'),
          })
          requestAnimationFrame(sample)
        }
        requestAnimationFrame(sample)
      })
      await row.locator('.qcard__submit').click()
      // The press folds the approval into its saved-origin mark at once; the
      // record the accepting response commits later changes nothing about it.
      await page.waitForFunction(() => document.querySelector('.owner-requests-record [data-request-id="r-tone"]'))
      await settled(page)
      const frames = await page.evaluate(() => { const list = window.foldFrames; window.foldFrames = null; return list })
      assert.ok(frames.every(frame => frame.approval !== frame.mark), `one of the approval or its mark in every frame: ${JSON.stringify(frames)}`)
      const foldAt = frames.findIndex(frame => frame.mark)
      assert.ok(foldAt > 0 && !frames[foldAt].record, 'the approval folds on the press, before the answer\'s record')
      assert.ok(frames.slice(foldAt).every(frame => frame.mark), 'and stays folded through the record')
      assert.ok((await trace(page).allTextContents()).some(text => text.includes('Publish')),
        'the unanswered approval leaves its saved-origin prompt mark')
      await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 1)
      await page.evaluate(() => window.turn.text('Answer accepted. '))
      await page.waitForFunction(() => document.body.textContent.includes('Answer accepted.'))
      assert.equal((await trace(page).allTextContents()).filter(text => text.includes('Publish')).length, 1,
        'first text adds no second mark')
    })
  })
}

for (const [device, viewport, mobile] of SIZES) {
  test(`running agent hides an unanswered panel, finishing moves it after latest reply (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      assert.equal(await live(page).count(), 1)
      assert.match(await precedingReply(page), /^The notes are drafted/)
      await shot(page, `rest-${device}.png`)
      await page.evaluate(() => window.turn.start())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      assert.equal(await live(page).count(), 0, 'old actionable panel is hidden while agent works')
      await shot(page, `running-hidden-${device}.png`)
      await assertFoldedHistory(page)
      assert.match(await trace(page).textContent(), /How formal should the release notes read\?/)
      assert.equal(await traceHeaders(page), 1, 'one labelled mark, its own header beside the reply’s ask step line, not two marks')
      await page.evaluate(() => { window.turn.text('The helper checked the links. '); window.turn.end() })
      await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'))
      assert.equal(await trace(page).count(), 1, 'the asking reply retains its one saved-origin mark')
      assert.equal(await traceHeaders(page), 1, 'the next reply adds no second mark for the same question')
      assert.match(await precedingReply(page), /^The helper checked the links/)
    })
  })

  test(`focus keeps the same mounted panel and draft through a turn; blur grace permits re-entry (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.clock.install()
      const textarea = page.locator('.owner-requests-row textarea')
      await textarea.focus()
      await textarea.fill('Plain and friendly')
      await textarea.evaluate(el => { el.setSelectionRange(5, 5) })
      const row = await page.locator('.owner-requests-row:not(.owner-requests-row--aside)').elementHandle()
      await page.evaluate(() => window.turn.start())
      await page.evaluate(() => window.turn.text('Checking links. '))
      assert.equal(await live(page).count(), 1)
      assert.equal(await trace(page).count(), 0)
      assert.equal(await textarea.inputValue(), 'Plain and friendly')
      assert.deepEqual(await textarea.evaluate(el => [el.selectionStart, el.selectionEnd]), [5, 5], 'the caret is untouched')
      assert.equal(await page.evaluate(el => el.isConnected, row), true)
      await shot(page, `running-pinned-${device}.png`)
      await blurBlock(page)
      await page.clock.fastForward(29000)
      assert.equal(await live(page).count(), 1, 'grace keeps panel available')
      await textarea.focus()
      await page.clock.fastForward(2000)
      assert.equal(await live(page).count(), 1, 'refocus cancels expiry')
      assert.equal(await textarea.inputValue(), 'Plain and friendly')
      await blurBlock(page)
      await page.clock.fastForward(30001)
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      assert.equal(await live(page).count(), 0, 'expired grace hides panel until finish')
      await shot(page, `grace-expired-${device}.png`)
      await page.evaluate(() => window.turn.end())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'))
      assert.match(await precedingReply(page), /^Checking links/)
      assert.equal(await page.locator('.owner-requests-row textarea').inputValue(), 'Plain and friendly')
    })
  })

  test(`re-entry after a finished turn places open requests after that reply (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&ended=1', async page => {
      assert.equal(await live(page).count(), 1)
      assert.match(await precedingReply(page), /^Helper 1 reported/)
    })
  })

  test(`re-entry keeps the live request's draft but drops a removed request's draft (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&onlyPublish=1', async page => {
      assert.equal(await live(page).count(), 1)
      assert.equal(await page.locator('[data-request-id="r-publish"] textarea').inputValue(), 'Keep this draft')
      await page.waitForFunction(() => {
        const saved = JSON.parse(localStorage.getItem('qa-draft:quiet:owner-requests') || 'null')
        return saved?.drafts?.['r-publish'] && !saved?.drafts?.['r-tone']
      })
      assert.match(await page.getByRole('textbox', { name: 'Message Möbius…' }).textContent(), /Drop this draft/,
        'a request closed while away is rescued to the composer')
    }, () => localStorage.setItem('qa-draft:quiet:owner-requests', JSON.stringify({
      version: 1, drafts: {
        'r-publish': { revision: 1, text: 'Keep this draft', selected: [] },
        'r-tone': { revision: 1, text: 'Drop this draft', selected: [] },
      }, files: [],
    })))
  })

  test(`a turn that withdraws the open request leaves only a folded saved record (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.evaluate(() => window.turn.start())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      await page.evaluate(() => { window.turn.withdraw(); window.turn.end() })
      await page.waitForFunction(() => !document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)'))
      await settled(page)
      assert.equal(await page.locator('.owner-requests-record').count(), 0, 'unanswered closure has no answer card')
      assert.equal(await trace(page).count(), 1, 'one historical mark remains')
      assert.match(await trace(page).textContent(), /How formal should the release notes read\?/)
      await assertFoldedHistory(page)
    })
  })

  // The withdrawal's projection drops the request before any read brings its
  // closure record; the view keeps the closed request as the mark's source
  // until that record lands (closedAwaitingRecord), so the mark never blinks.
  test(`a question withdrawn mid-run keeps its mark in every frame (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.evaluate(() => window.turn.start())
      await page.waitForFunction(() => document.querySelector('.owner-requests-row--aside'))
      await page.evaluate(() => {
        window.markFrames = []
        const tick = () => { if (window.markFrames) { window.markFrames.push(document.querySelectorAll('.owner-requests-row--aside').length); requestAnimationFrame(tick) } }
        tick()
        window.turn.withdraw()
      })
      await settled(page)
      const frames = await page.evaluate(() => { const list = window.markFrames; window.markFrames = null; return list })
      assert.deepEqual([...new Set(frames)], [1], `marks per frame: ${frames.join(' ')}`)
    })
  })
}
