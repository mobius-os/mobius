// Mounted shell contract for open owner requests across running and finished replies:
// a running turn, drafts through it, withdrawals.
// The real App runs in Chromium against the in-page fake backend fixture.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'
import { SIZES, quietPages, live, askedMark, precedingReply, watchBlock, assertBlockStayed, assertBlockSteppedAside } from './ownerBlockQuietPage.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted quiet-turn block test')
const { skip } = shell
const withPage = quietPages(shell)

const said = (page, words) => page.waitForFunction(text => [...document.querySelectorAll('.chat__reply')].some(node => node.textContent.includes(text)), words)
// Every frame: where the asking reply's text is on screen.
const watchText = (page, words) => page.evaluate(text => {
  window.textTops = []
  const read = () => {
    if (!window.textTops) return
    const line = [...document.querySelectorAll('.chat__reply .chat__text')].find(node => node.textContent.includes(text) && node.checkVisibility())
    if (line) window.textTops.push(Math.round(line.getBoundingClientRect().top))
    requestAnimationFrame(read)
  }
  read()
}, words)
const textTops = page => page.evaluate(() => { const list = window.textTops; window.textTops = null; return list })
const ended = page => page.waitForFunction(() => !document.querySelector('.chat__stop'))

for (const [device, viewport, mobile] of SIZES) {
  test(`an open question steps aside for a whole turn, comes back below its reply, and nothing above it moves (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      assert.match(await precedingReply(page), /^The notes are drafted/)
      await shot(page, `rest-${device}.png`)
      await watchBlock(page)
      await watchText(page, 'The notes are drafted')
      await page.evaluate(() => window.turn.start())
      await page.waitForFunction(() => document.body.textContent.includes('Thinking'))
      await settled(page)
      await shot(page, `running-${device}.png`)
      assert.equal(await page.locator('.chat__jump-latest').count(), 0, 'no arrow down to the room the question left')
      assert.equal(await askedMark(page).count(), 0, 'the question leaves no mark behind')
      await page.evaluate(() => window.turn.text('The helper checked the links. '))
      await said(page, 'The helper checked the links.')
      assert.equal(await live(page).count(), 0)
      await page.evaluate(() => window.turn.end())
      await ended(page)
      await settled(page)
      await shot(page, `returned-${device}.png`)
      assert.equal(await askedMark(page).count(), 0, 'nor does the turn’s end')
      assert.match(await precedingReply(page), /^The helper checked the links/)
      await assertBlockSteppedAside(page)
      const tops = await textTops(page)
      assert.ok(Math.max(...tops) - Math.min(...tops) <= 1, `the text above never moved: ${[...new Set(tops)].join(' ')}`)
    })
  })

  for (const how of ['a turn', 'a partial Submit']) {
    test(`questions filling the view leave the conversation in it, not an empty screen, at ${how} (${device})`, { skip }, async () => {
      await withPage({ ...viewport, height: 560 }, mobile, '&readable=1&persist=1', async page => {
        const submit = page.locator('.owner-requests-row .qcard__submit')
        if (how !== 'a turn') await page.locator('.owner-requests-row [data-request-id="r-tone"] [role="radio"]').first().click()
        await page.evaluate(() => document.activeElement?.blur())
        await submit.scrollIntoViewIfNeeded()
        await settled(page)
        if (how === 'a turn') await page.evaluate(() => window.turn.start())
        else await submit.click()
        await page.waitForSelector('.chat__stop')
        await settled(page)
        assert.equal(await live(page).count(), 0)
        await shot(page, `tall-${how === 'a turn' ? 'turn' : 'submit'}-${device}.png`)
        const last = page.locator(how === 'a turn' ? '.chat__list :text("Thinking")' : '.owner-requests-record').last()
        const { y } = await last.boundingBox()
        assert.ok(y >= 0 && y < 480, `what comes last is in view: ${y}`)
      })
    })
  }

  test(`a pick made before a turn keeps the block through all of it, even once undone (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&mixed=1', async page => {
      const pick = page.locator('.owner-requests-row [data-request-id="r-publish"] [role="radio"]').first()
      await pick.click()
      await page.evaluate(() => document.activeElement?.blur())
      await watchBlock(page)
      await page.evaluate(() => { window.turn.start(); window.turn.text('Checking links. ') })
      await said(page, 'Checking links.')
      await pick.click()
      assert.equal(await pick.getAttribute('aria-checked'), 'false')
      await page.evaluate(() => document.activeElement?.blur())
      await settled(page)
      const asks = await live(page).evaluateAll(nodes => nodes.map(node => node.dataset.requestId).join(','))
      await page.evaluate(() => window.turn.end())
      await ended(page)
      await settled(page)
      await assertBlockStayed(page, asks)
    })
  })

  test(`an open file chooser keeps the block through a turn, and its file lands on the answer (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await watchBlock(page)
      const chooser = page.waitForEvent('filechooser')
      await page.locator('.owner-requests-row .qcard__attach').first().click()
      const files = await chooser
      await page.evaluate(() => { window.turn.start(); window.turn.text('Checking links. ') })
      await said(page, 'Checking links.')
      await files.setFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('notes') })
      await page.locator('.owner-requests-row [data-request-id="r-tone"]').getByText('notes.txt').first().waitFor()
      await page.evaluate(() => window.turn.end())
      await ended(page)
      await settled(page)
      await assertBlockStayed(page)
    })
  })

  test(`typing an answer goes on through a turn: the same box, text, caret and focus (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      const textarea = page.locator('.owner-requests-row textarea')
      await textarea.focus()
      await textarea.fill('Plain and friendly')
      await textarea.evaluate(el => { el.setSelectionRange(5, 5) })
      await watchBlock(page)
      await page.evaluate(() => window.turn.start())
      await page.evaluate(() => window.turn.text('Checking links. '))
      await said(page, 'Checking links.')
      await page.keyboard.type('ish')
      await page.evaluate(() => window.turn.end())
      await ended(page)
      await settled(page)
      assert.equal(await textarea.inputValue(), 'Plainish and friendly')
      assert.deepEqual(await textarea.evaluate(el => [document.activeElement === el, el.selectionStart, el.selectionEnd]), [true, 8, 8])
      await assertBlockStayed(page)
    })
  })

  test(`a partial answer sets the other question aside from the press, back below the reply at its end (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '&mixed=1&persist=1', async page => {
      const row = page.locator('.owner-requests-row:not(.owner-requests-row--aside):visible')
      await row.locator('[data-request-id="r-tone"] textarea').fill('Plain')
      await row.locator('[data-request-id="r-tone"] textarea').evaluate(el => el.blur())
      await page.evaluate(() => {
        window.splitFrames = []
        const sample = () => {
          if (!window.splitFrames) return
          const approval = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id="r-publish"]')
          const record = document.querySelector('.owner-requests-record [data-request-id="r-tone"]')
          window.splitFrames.push(`${approval ? 'open' : 'aside'} ${!record ? 'unsent' : !approval ? 'sent'
            : record.compareDocumentPosition(approval) & Node.DOCUMENT_POSITION_FOLLOWING ? 'sent above' : 'misplaced'}`)
          requestAnimationFrame(sample)
        }
        requestAnimationFrame(sample)
      })
      await row.locator('.qcard__submit').click()
      await page.waitForFunction(() => JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')?.open?.length === 1)
      await page.evaluate(() => window.turn.text('Answer accepted. '))
      await said(page, 'Answer accepted.')
      await page.evaluate(() => window.turn.end())
      await ended(page)
      await settled(page)
      const frames = await page.evaluate(() => { const list = window.splitFrames; window.splitFrames = null; return list })
      assert.deepEqual(frames.filter((frame, i) => frame !== frames[i - 1]), ['open unsent', 'aside sent', 'open sent above'])
      assert.equal(await askedMark(page).count(), 0, 'with no mark where it was asked')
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

  test(`a turn that withdraws the open question leaves no mark of it in any frame (${device})`, { skip }, async () => {
    await withPage(viewport, mobile, '', async page => {
      await page.evaluate(() => window.turn.start())
      await page.waitForSelector('.chat__stop')
      await page.evaluate(() => {
        window.markFrames = []
        const tick = () => { if (window.markFrames) { window.markFrames.push(document.querySelectorAll('.owner-requests-row--aside').length); requestAnimationFrame(tick) } }
        tick()
        window.turn.withdraw()
      })
      await page.waitForFunction(() => !document.querySelector('.owner-requests-row'))
      await page.evaluate(() => window.turn.end())
      await ended(page)
      await settled(page)
      const frames = await page.evaluate(() => { const list = window.markFrames; window.markFrames = null; return list })
      assert.deepEqual([...new Set(frames)], [0], `marks per frame: ${frames.join(' ')}`)
      assert.equal(await page.locator('.owner-requests-record').count(), 0, 'unanswered closure has no answer card')
    })
  })
}
