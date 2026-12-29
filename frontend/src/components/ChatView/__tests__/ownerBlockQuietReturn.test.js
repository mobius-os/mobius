// Mounted shell contract for open owner requests across running and finished replies:
// reloads, another tab's turns, and leaving the chat and coming back.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import { SIZES, quietPages, live, trace, precedingReply, blurBlock } from './ownerBlockQuietPage.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted quiet-turn return test')
const { skip } = shell
const withPage = quietPages(shell)

for (const [device, viewport, mobile] of SIZES) {
  test(`reload at rest derives the latest reply and keeps the answer draft (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&ended=1', async page => {
      await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Keep after reload')
      await page.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Keep after reload'))
      await page.goto(`${shell.origin}/shell/?chat=quiet&ended=1`)
      await page.waitForFunction(() => {
        const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
          .find(node => node.checkVisibility({ checkVisibilityCSS: true }))
        return row?.previousElementSibling?.textContent?.includes('Helper 1 reported')
      })
      assert.match(await precedingReply(page), /^Helper 1 reported/)
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep after reload')
    })
  })

  test(`reload during a run releases tab-local pin and restores the answer at finish (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
      await textarea.fill('Keep through run reload')
      await page.evaluate(() => document.activeElement.blur())
      await page.evaluate(() => window.turn.start())
      await page.goto(`${shell.origin}/shell/?chat=quiet&running=1`)
      await trace(page).first().waitFor()
      assert.equal(await live(page).count(), 0, 'reload has no engagement pin')
      await page.evaluate(() => window.turn.end())
      await live(page).first().waitFor()
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep through run reload')
    })
  })

  test(`reload during grace releases the pin without losing the answer (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.clock.install()
      const textarea = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea')
      await textarea.focus()
      await textarea.fill('Keep through grace reload')
      await page.evaluate(() => window.turn.start())
      assert.equal(await live(page).count(), 1)
      await blurBlock(page)
      await page.clock.fastForward(10000)
      assert.equal(await live(page).count(), 1, 'grace had not expired before reload')
      await page.goto(`${shell.origin}/shell/?chat=quiet&running=1`)
      await trace(page).first().waitFor()
      assert.equal(await live(page).count(), 0, 'reload does not restore a tab-local grace pin')
      await page.evaluate(() => window.turn.end())
      await live(page).first().waitFor()
      assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep through grace reload')
    })
  })
}

// Every frame of the visible list: whether the observed reply is drawn, the
// DOM order of the other tab's message, that reply and the open block, their
// document positions (top + scrollTop), and the scroll position.
const recordObservedEnd = (page, ownerText, replyText) => page.evaluate(([owner, prose]) => {
  window.observedFrames = []
  window.observedFramesOn = true
  const tick = () => {
    if (!window.observedFramesOn) return
    const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
    const scroller = list?.closest('.chat__scroll')
    const rows = [...(list?.children || [])]
    const at = predicate => rows.findIndex(predicate)
    const userAt = at(node => node.textContent.includes(owner))
    const replyAt = at(node => node.matches('.chat__reply') && node.textContent.includes(prose))
    const blockAt = at(node => node.matches('.owner-requests-row:not(.owner-requests-row--aside)') && node.querySelector('[data-request-id]'))
    const view = scroller?.getBoundingClientRect()
    const doc = i => (i < 0 || !view ? null : Math.round(rows[i].getBoundingClientRect().top - view.top + scroller.scrollTop))
    window.observedFrames.push({ t: Math.round(performance.now()), userAt, replyAt, blockAt,
      userDoc: doc(userAt), replyDoc: doc(replyAt), scrollTop: Math.round(scroller?.scrollTop ?? -1),
      bottom: scroller ? Math.round(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) : null })
    requestAnimationFrame(tick)
  }
  tick()
}, [ownerText, replyText])

const assertObservedEnd = (frames, label) => {
  const seen = frames.findIndex(frame => frame.replyAt >= 0)
  assert.ok(seen >= 0, `${label}: the observed reply was drawn`)
  const after = frames.slice(seen)
  const gone = after.find(frame => frame.replyAt < 0)
  assert.equal(gone, undefined, `${label}: the observed reply never disappears (${JSON.stringify(gone)})`)
  const early = frames.find(frame => frame.blockAt >= 0 && (frame.blockAt < frame.userAt || frame.blockAt < frame.replyAt))
  assert.equal(early, undefined, `${label}: the reopened block is never drawn above the new message or its reply (${JSON.stringify(early)})`)
  const userDocs = new Set(frames.filter(frame => frame.userAt >= 0).map(frame => frame.userDoc))
  assert.equal(userDocs.size, 1, `${label}: the other tab's message never moves in the document (${[...userDocs]})`)
  const replyDocs = new Set(after.map(frame => frame.replyDoc))
  assert.equal(replyDocs.size, 1, `${label}: the reply never moves in the document (${[...replyDocs]})`)
  const back = frames.findIndex((frame, i) => i > 0 && frame.scrollTop < frames[i - 1].scrollTop)
  assert.equal(back, -1, `${label}: a bottom-pinned view only follows down (${JSON.stringify(frames.slice(Math.max(0, back - 1), back + 1))})`)
}

for (const [device, viewport, mobile] of SIZES) {
  {
    test(`a turn another tab started keeps its observed reply through its end (${device})`, { skip }, async () => {
      await withPage(viewport, mobile, '', async page => {
        // An earlier observed turn already promoted a reply in this tab.
        await page.evaluate(() => { window.turn.start('observed-1', 'From my phone: check the links.'); window.turn.text('Every link resolves. ') })
        await page.waitForFunction(() => document.body.textContent.includes('Every link resolves.'))
        await page.evaluate(() => window.turn.end())
        await page.waitForFunction(() => document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'))
        await settled(page)
        const owner = 'From my laptop: which font fits the notes?'
        const prose = 'Inter is a solid choice for the notes.'
        await page.evaluate(text => window.turn.start('observed-2', text), owner)
        await page.waitForFunction(text => document.body.textContent.includes(text), owner)
        await page.evaluate(text => window.turn.text(text), prose)
        await page.waitForFunction(text => [...document.querySelectorAll('.chat__reply')].some(node => node.textContent.includes(text)), prose)
        // The owner follows the reply at the bottom, as the live check did.
        const box = await page.locator('.chat__scroll:visible').boundingBox()
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
        await page.mouse.wheel(0, -200)
        await settled(page)
        await page.mouse.wheel(0, 5000)
        await settled(page)
        assert.equal(await page.evaluate(() => {
          const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
          return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2
        }), true, 'the view is pinned at the bottom before the turn ends')
        await recordObservedEnd(page, owner, prose)
        await page.evaluate(() => window.turn.end())
        await settled(page)
        const frames = await page.evaluate(() => { window.observedFramesOn = false; return window.observedFrames })
        assertObservedEnd(frames, device)
        const last = frames.at(-1)
        assert.ok(last.blockAt > last.replyAt && last.replyAt > last.userAt, 'the reopened block ends up after the observed reply')
      })
    })
  }
}

test('switching chats and back releases the old pin but keeps that chat’s answer (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    const textarea = page.locator('.owner-requests-row textarea')
    await textarea.focus()
    await textarea.fill('Keep after chat switch')
    await page.evaluate(() => window.turn.start())
    assert.equal(await live(page).count(), 1, 'focused block survives the start')
    await page.goto(`${shell.origin}/shell/?chat=other`)
    await page.waitForURL(/chat=other/)
    await page.waitForFunction(() => !document.querySelector('.owner-requests-row'))
    await page.goto(`${shell.origin}/shell/?chat=quiet&running=1`)
    await trace(page).waitFor()
    assert.equal(await live(page).count(), 0, 'the previous chat’s pin is gone')
    await page.evaluate(() => window.turn.end())
    await live(page).waitFor()
    assert.equal(await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').inputValue(), 'Keep after chat switch')
  })
})

test('a question closed while another chat is open rescues its draft on return (desktop)', { skip }, async () => {
  await withPage(SIZES[1][1], false, '', async page => {
    await page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible textarea').fill('Use this as a message')
    await page.waitForFunction(() => localStorage.getItem('qa-draft:quiet:owner-requests')?.includes('Use this as a message'))
    await page.goto(`${shell.origin}/shell/?chat=other`)
    await page.waitForURL(/chat=other/)
    await page.waitForFunction(() => !document.querySelector('.owner-requests-row'))
    const key = 'qa-draft:quiet:owner-requests'
    const saved = JSON.parse(await page.evaluate(name => localStorage.getItem(name), key))
    saved.files = [{ name: 'closed-brief.pdf', size: 5, mime_type: 'application/pdf', group: 'r-tone', status: 'done' }]
    await page.addInitScript(({ name, value }) => localStorage.setItem(name, value), { name: key, value: JSON.stringify(saved) })
    await page.goto(`${shell.origin}/shell/?chat=quiet&onlyPublish=1`)
    await page.locator('.chat__list:visible').first().waitFor()
    await page.waitForFunction(() => [...document.querySelectorAll('[role="textbox"]')]
      .some(el => el.textContent.includes('Use this as a message')))
    assert.match(await page.getByRole('textbox', { name: 'Message Möbius…' }).textContent(), /Use this as a message/)
    assert.match(await page.locator('.chat__attach-tray').first().textContent(), /closed-brief/)
  })
})
