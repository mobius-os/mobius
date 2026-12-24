// While the agent works, its one line (foldFinishedReply, live) collects each
// finished step and counts up; the current step streams below it. The real
// App and scroll controller run in Chromium over an in-page fake backend
// (quietReply.fixture.jsx) that sends the reply one step at a time:
// - a step moves into the line only once the next step or text has started,
//   in place, so nothing the reader sees moves (following the tail, following
//   a reply taller than the screen, or scrolled up);
// - until the reply's first text its steps share the one row they already
//   have, and the line takes that row's place when the text arrives;
// - the line is the same element live and finished, so an opened line stays
//   open when the run ends, and after a reload mid-run;
// - only its label ticks, and not while the tab is hidden;
// - a run waiting on the owner says so.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'quietReply.fixture.jsx', 'the mounted live quiet-reply test')
const { skip } = shell

const SIZES = [{ width: 1280, height: 900 }, { width: 426, height: 860 }]
// The shell can keep an earlier pane's copy of the chat; the visible one counts.
const LINE = '.chat__reply-fold .chat__activity-header:visible'

async function open(viewport, query) {
  const page = await shell.browser.newPage({ viewport })
  const errors = []
  page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
  await page.goto(`${shell.origin}/shell/?chat=quiet&state=live&${query}`)
  await page.waitForSelector('.chat__list .chat__reply', { timeout: 60000 })
  await settled(page)
  return { page, errors }
}

async function wheel(page, deltaY) {
  const box = await page.locator('.chat__scroll:has(.chat__msg)').boundingBox()
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.wheel(0, deltaY)
  await page.waitForTimeout(400)
  await settled(page)
}

async function next(page, half = false) {
  await page.evaluate(half => window.next(half), half)
  await page.waitForTimeout(120)
  await settled(page)
}

// The running reply's visible blocks, top to bottom, with where they sit.
function snapshot(page) {
  return page.evaluate(() => {
    const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
    const scroller = list.closest('.chat__scroll')
    const top = node => node.getBoundingClientRect().top - scroller.getBoundingClientRect().top
    const reply = [...list.querySelectorAll('.chat__reply')].at(-1)
    const blocks = [...reply.querySelectorAll('.chat__tools, .chat__text')]
      .filter(node => node.checkVisibility() && !node.querySelector('.chat__tools') && node.getBoundingClientRect().height > 0)
      .map(node => ({ top: top(node), text: node.textContent.trim().slice(0, 40), line: !!node.closest('.chat__reply-fold') }))
    const owner = [...list.querySelectorAll('.chat__msg--user')].find(node => node.textContent.includes('dark mode switch'))
    const tidy = [...list.querySelectorAll('.chat__msg--user')].find(node => node.textContent.includes('Tidy part 3'))
    return {
      blocks, owner: top(owner), tidy: tidy && top(tidy), mode: scroller.dataset.scrollMode,
      height: scroller.clientHeight, label: reply.querySelector('.chat__reply-fold:not([hidden]) .chat__activity-label-text')?.textContent ?? null,
    }
  })
}

const near = (a, b) => Math.abs(a - b) <= 1

for (const viewport of SIZES) {
  test(`each finished step moves into the line in place; the running step stays below it (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'lead=1&upto=2')
    try {
      await wheel(page, 4000)
      let before = await snapshot(page)
      assert.equal(before.label, null, 'no line while the first step is still running')
      for (let step = 1; step <= 11; step += 1) {
        for (const half of [true, false]) {
          await next(page, half)
          const after = await snapshot(page)
          const what = `step ${step}${half ? ' started' : ' done'}`
          assert.ok(near(after.owner, before.owner), `${what}: the owner's message holds (${before.owner} -> ${after.owner})`)
          const tail = after.blocks.at(-1)
          assert.equal(tail.line, false, `${what}: the current step is never inside the line`)
          if (half && step !== 5) assert.match(tail.text, /…|Thinking|Viewing/, `${what}: the running step shows (${tail.text})`)
          for (const block of before.blocks) {
            const still = after.blocks.find(other => other.text === block.text && !block.line)
            if (still) assert.ok(near(still.top, block.top), `${what}: "${block.text}" holds (${block.top} -> ${still.top})`)
          }
          const lineBefore = before.blocks.find(block => block.line)
          const lineAfter = after.blocks.find(block => block.line)
          if (lineBefore) assert.ok(lineAfter && near(lineAfter.top, lineBefore.top), `${what}: the line holds`)
          // The step that moved in leaves its place to the one now running.
          const gone = before.blocks.at(-1)
          if (!gone.line && !after.blocks.some(block => block.text === gone.text)) {
            // (The first one to move in leaves its place to the line itself.)
            const taker = lineBefore ? tail : lineAfter
            assert.ok(near(taker.top, gone.top), `${what}: the finished step's place is taken, not closed up (${gone.top} -> ${taker.top})`)
          }
          before = after
        }
      }
      assert.match(before.label, /^Working for 2 min · 9 steps$/)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`following a reply taller than the screen, the tail stays in view as steps move in (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'long=1&upto=12')
    try {
      await wheel(page, 4000)
      for (let step = 0; step < 12; step += 1) {
        await next(page)
        const now = await snapshot(page)
        assert.equal(now.mode, 'FOLLOW_BOTTOM', `step ${step}: the reader still follows`)
        const tail = now.blocks.at(-1)
        assert.ok(tail.top > 0 && tail.top < now.height - 20, `step ${step}: the newest step is in view (${tail.top})`)
      }
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`scrolled up, an earlier message holds while steps move in (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'long=1&upto=12')
    try {
      await wheel(page, 4000)
      await wheel(page, -viewport.height * 2)
      const before = await snapshot(page)
      assert.ok(before.tidy != null && before.tidy > -200 && before.tidy < viewport.height, `the earlier message is in view (${before.tidy})`)
      for (let step = 0; step < 6; step += 1) await next(page)
      const after = await snapshot(page)
      assert.ok(near(after.tidy, before.tidy), `the message the reader was reading holds (${before.tidy} -> ${after.tidy})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

test('the same line goes from Working to Worked: an opened line stays open and in place', { skip }, async () => {
  const { page, errors } = await open({ width: 1280, height: 900 }, '')
  try {
    await page.locator(LINE).first().click()
    await settled(page)
    const before = await page.evaluate(() => {
      const line = [...document.querySelectorAll('.chat__reply-fold .chat__activity-header')].find(node => node.checkVisibility())
      window.quietLine = line
      return { top: line.getBoundingClientRect().top, text: line.textContent }
    })
    assert.match(before.text, /^Working for/)
    await page.evaluate(() => window.finish())
    await page.locator(LINE).filter({ hasText: /^Worked for/ }).first().waitFor({ timeout: 30000 })
    await settled(page)
    const after = await page.evaluate(() => {
      const line = [...document.querySelectorAll('.chat__reply-fold .chat__activity-header')].find(node => node.checkVisibility())
      return { same: line === window.quietLine, top: line.getBoundingClientRect().top, expanded: line.getAttribute('aria-expanded') }
    })
    assert.equal(after.same, true, 'the line element is kept, not remounted')
    assert.equal(after.expanded, 'true', 'and stays open')
    assert.ok(near(after.top, before.top), `and in place (${before.top} -> ${after.top})`)
    assert.equal(await page.evaluate(() => [...document.querySelectorAll('.chat__reply-fold-body:not([hidden])')]
      .some(body => body.textContent.includes('mostly wiring'))), true, 'the progress message moved inside, where it was')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

for (const viewport of SIZES) {
  test(`a step the reader opened stays open in its place until they close it (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'upto=9')
    // The build step runs, and the reader opens it to follow its output.
    const row = page.locator('.chat__reply .chat__tools:not(.chat__reply-fold):visible').filter({ hasText: /build/i }).last()
    const header = row.locator('[aria-expanded]').first()
    const state = () => header.evaluate(node => ({
      same: node === window.openedRow, expanded: node.getAttribute('aria-expanded'),
      inLine: !!node.closest('.chat__reply-fold-body'), top: node.getBoundingClientRect().top,
    }))
    try {
      await next(page, true)
      assert.equal(await row.count(), 1, 'the running step shows')
      await header.click()
      await settled(page)
      await header.evaluate(node => { window.openedRow = node; node.focus() })
      const before = await state()
      assert.equal(before.expanded, 'true')
      const holds = async what => {
        const now = await state()
        assert.deepEqual([now.same, now.expanded, now.inLine], [true, 'true', false], what)
        assert.equal(await header.evaluate(node => node === document.activeElement), true, `${what}: keeps the keyboard's place`)
        return now
      }
      await next(page)
      assert.ok(near((await holds('when it finishes')).top, before.top), 'when it finishes, it does not move')
      await next(page, true)
      assert.ok(near((await holds('when the next step starts')).top, before.top), 'when the next step starts, it does not move')
      const count = (await snapshot(page)).label
      assert.match(count, /· 8 steps$/, 'the line still counts it')
      await next(page)
      await next(page)
      await page.evaluate(() => { window.answer(); window.finish() })
      await page.locator(LINE).filter({ hasText: /^Worked for/ }).first().waitFor({ timeout: 30000 })
      await settled(page)
      await holds('when the run ends')
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

test('a step the reader closed again moves into the line like the others', { skip }, async () => {
  const { page, errors } = await open(SIZES[0], 'upto=9')
  const row = page.locator('.chat__reply .chat__tools:not(.chat__reply-fold):visible').filter({ hasText: /build/i })
  try {
    await next(page, true)
    await row.locator('[aria-expanded]').first().click()
    await next(page)
    await row.locator('[aria-expanded="true"]').first().click()
    await next(page)
    await next(page)
    assert.equal(await row.count(), 0)
    assert.match((await snapshot(page)).label, /· 9 steps$/, 'and is counted there')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('steps left open read as finished and keep the row gap while later steps run', { skip }, async () => {
  const { page, errors } = await open(SIZES[0], 'check=1&upto=9')
  const rows = page.locator('.chat__reply .chat__reply-fold-part > .chat__tools:visible')
  const header = text => rows.filter({ hasText: text }).last().locator('[aria-expanded]').first()
  try {
    await next(page, true)
    await header(/build/i).click()
    await next(page)
    await next(page, true)
    await header(/Thinking/).click()
    await next(page)
    await next(page, true)
    const thought = header(/Thought for/)
    assert.equal(await thought.getAttribute('aria-expanded'), 'true', 'the finished thought stays open')
    assert.doesNotMatch(await thought.getAttribute('aria-label'), /in progress/)
    const gaps = await rows.evaluateAll(nodes => nodes.slice(1)
      .map((node, at) => node.getBoundingClientRect().top - nodes[at].getBoundingClientRect().bottom))
    assert.ok(gaps.length >= 2 && gaps.every(gap => gap >= 3), `every row keeps its gap (${gaps})`)
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('a saved run opened inside the line closes with the line', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: SIZES[0] })
  const run = page.locator('.chat__reply .chat__activity-header:visible').filter({ hasText: /Edited code/ })
  try {
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&compact=1`)
    const line = page.locator(LINE).first()
    await line.waitFor({ timeout: 60000 })
    await settled(page)
    await line.click()
    await run.click()
    await settled(page)
    assert.equal(await run.getAttribute('aria-expanded'), 'true')
    await line.click()
    await settled(page)
    assert.equal(await run.count(), 0, 'it does not come out of the closed line')
    await line.click()
    await settled(page)
    assert.equal(await run.getAttribute('aria-expanded'), 'true', 'and is still open inside it')
  } finally {
    await page.close()
  }
})

test('a picture an ordinary step made keeps the row gap above it', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: SIZES[0] })
  try {
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&picture=1`)
    const files = page.locator('.chat__reply .chat__attachments:has(.chat__generated-image):visible')
    await files.waitFor({ timeout: 60000 })
    await settled(page)
    const gap = await files.evaluate(node => node.getBoundingClientRect().top - node.previousElementSibling.getBoundingClientRect().bottom)
    assert.ok(near(gap, 4), `gap ${gap}`)
  } finally {
    await page.close()
  }
})

test('when an earlier note folds at the end, the same opened line moves up to it', { skip }, async () => {
  const { page, errors } = await open({ width: 1280, height: 900 }, 'lead=1')
  try {
    await page.locator(LINE).first().click()
    await settled(page)
    await page.evaluate(() => {
      window.quietLine = [...document.querySelectorAll('.chat__reply-fold .chat__activity-header')].find(node => node.checkVisibility())
    })
    const lead = () => page.evaluate(() => [...document.querySelectorAll('.chat__text')].find(node => node.checkVisibility() && node.textContent.includes('header reads its colours'))
      ?.closest('.chat__reply-fold-body') ? 'inside' : 'outside')
    assert.equal(await lead(), 'outside', 'the note shows above the line while the agent works')
    await page.evaluate(() => window.finish())
    await page.locator(LINE).filter({ hasText: /^Worked for/ }).first().waitFor({ timeout: 30000 })
    await settled(page)
    const after = await page.evaluate(() => {
      const line = [...document.querySelectorAll('.chat__reply-fold .chat__activity-header')].find(node => node.checkVisibility())
      const note = [...document.querySelectorAll('.chat__text')].find(node => node.checkVisibility() && node.textContent.includes('header reads its colours'))
      return { same: line === window.quietLine, expanded: line.getAttribute('aria-expanded'),
        noteBelow: !!note && !!(line.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING) }
    })
    assert.equal(after.same, true, 'the line element is moved, not drawn again')
    assert.equal(after.expanded, 'true')
    assert.equal(await lead(), 'inside', 'the note folds into the line')
    assert.equal(after.noteBelow, true, 'below the line, in its original place among the steps')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('a dropped stream replays the run: the open line keeps its place and count; a reload counts the same', { skip }, async () => {
  const { page, errors } = await open({ width: 426, height: 860 }, 'upto=8')
  try {
    await page.locator(LINE).first().click()
    await settled(page)
    const before = await snapshot(page)
    const lineTop = () => page.locator(LINE).first().boundingBox().then(box => box.y)
    const top = await lineTop()
    const opens = await page.evaluate(() => window.streamOpens)
    await page.evaluate(() => window.drop())
    await page.waitForFunction(count => window.streamOpens > count, opens, { timeout: 30000 })
    await page.waitForTimeout(300)
    await settled(page)
    const replayed = await snapshot(page)
    assert.equal(replayed.label, before.label, 'the replay does not count a step twice')
    assert.match(replayed.label, /· 5 steps$/)
    assert.equal(await page.locator(LINE).first().getAttribute('aria-expanded'), 'true', 'the line stays open')
    assert.ok(near(await lineTop(), top), 'and in place')
    await next(page)
    assert.match((await snapshot(page)).label, /· 6 steps$/, 'and keeps counting after it')
    // The address the shell shows may drop the fixture's query: load it again.
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=live&upto=9`)
    await page.locator(LINE).first().waitFor({ timeout: 60000 })
    await settled(page)
    assert.match((await snapshot(page)).label, /^Working for 2 min · 6 steps$/)
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

for (const viewport of SIZES) {
  test(`before its first text a reply stays one row per stretch; the line then takes the first one's place (${viewport.width}px)`, { skip }, async () => {
    const { page, errors } = await open(viewport, 'upto=1')
    try {
      await wheel(page, 4000)
      const first = await snapshot(page)
      assert.equal(first.blocks.length, 1, 'the first step has one row')
      // The three reads: no row is added and none moves.
      for (let step = 1; step <= 3; step += 1) {
        for (const half of [true, false]) {
          await next(page, half)
          const now = await snapshot(page)
          assert.equal(now.label, null, 'no line yet')
          assert.equal(now.blocks.length, 1, `still one row: ${JSON.stringify(now.blocks)}`)
          assert.ok(near(now.blocks[0].top, first.blocks[0].top) && near(now.owner, first.owner), 'nothing moves')
        }
      }
      await next(page) // the Memory lookup, which always has its own row
      const before = await snapshot(page)
      assert.equal(before.label, null)
      await next(page) // the first text
      const after = await snapshot(page)
      assert.match(after.label, /^Working for .* · 4 steps$/)
      assert.ok(near(after.blocks[0].top, before.blocks[0].top) && after.blocks[0].line, 'the line takes the first row’s place')
      const memory = shot => shot.blocks.find(block => block.text.startsWith('Searched Memory'))
      assert.ok(near(memory(after).top, memory(before).top), 'the Memory lookup holds')
      assert.ok(near(after.owner, before.owner), 'so does the owner’s message')
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

test('only the label ticks, each second at first, and not while the tab is hidden', { skip }, async () => {
  const { page, errors } = await open({ width: 1280, height: 900 }, 'lead=1&upto=4&started=4000')
  try {
    const label = () => page.locator(`${LINE} .chat__activity-label-text`).first().textContent()
    const first = await label()
    assert.match(first, /^Working for \d+s · 2 steps$/)
    assert.equal(await page.getByRole('button', { name: /^Working · 2 steps$/ }).count() >= 1, true, 'the button name leaves the ticking time out')
    const changed = await page.evaluate(async () => {
      const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
      const touched = new Set()
      const observer = new MutationObserver(records => records.forEach(record => touched.add(record.target)))
      observer.observe(list, { subtree: true, childList: true, characterData: true, attributes: true })
      await new Promise(resolve => setTimeout(resolve, 2300))
      observer.disconnect()
      return [...touched].map(node => (node.nodeType === 3 ? node.parentElement : node))
        .map(node => (node.closest('.chat__activity-label') ? 'label' : node.className || node.nodeName))
    })
    assert.ok(changed.length > 0 && changed.every(part => part === 'label'), `only the label changed: ${JSON.stringify(changed)}`)
    const second = await label()
    assert.notEqual(second, first, `it counts up (${first} -> ${second})`)
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })
      document.dispatchEvent(new Event('visibilitychange'))
    })
    const hidden = await label()
    await page.waitForTimeout(2200)
    assert.equal(await label(), hidden, 'a hidden tab does not tick')
    await page.evaluate(() => {
      delete document.hidden
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await page.waitForTimeout(200)
    assert.notEqual(await label(), hidden, 'it catches up when shown again')
    assert.equal(await page.locator('.chat__reply-fold [aria-live]').count(), 0, 'and is never announced')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('a run waiting on the owner says so, not Working', { skip }, async () => {
  const { page, errors } = await open({ width: 426, height: 860 }, 'ask=1')
  try {
    await page.waitForSelector(LINE, { timeout: 30000 })
    assert.match(await page.locator(LINE).first().textContent(), /^Waiting for you · 9 steps$/)
    assert.equal(await page.locator('.chat__reply-fold .chat__activity--running').count(), 0, 'no working shimmer')
    assert.equal(await page.getByText('Keep the switch in the header, or move it to Settings?').count(), 1, 'the question stays')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

for (const viewport of SIZES) {
  test(`a search match inside a folded note opens the line and is highlighted, in one move (${viewport.width}px)`, { skip }, async () => {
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
      assert.equal(await page.locator(LINE).first().getAttribute('aria-expanded'), 'false', 'a visible match leaves the line closed')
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
      assert.equal(shown.inFold, true, 'inside the opened line')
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
