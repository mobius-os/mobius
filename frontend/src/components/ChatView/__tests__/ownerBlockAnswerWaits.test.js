// Mounted contract for a submitted approval that waits: given while another
// turn runs, it is only in the chat's queue until that turn takes it, or until
// its own turn starts, which can take many minutes. From Submit's press on it is one
// card, at one place and one size, whatever is read again meanwhile. The real
// App runs against ownerBlockRestart.fixture.jsx, and every frame is read.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'the mounted waiting answer test')
const { skip } = shell
const SIZES = [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]

async function withPage([, viewport, mobile], query, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=restart&${query}`)
    await page.waitForSelector('[data-request-id="r-publish"]', { timeout: 60000 })
    await settled(page)
    return await run(page)
  } finally { await context.close() }
}

// Each distinct frame: every copy of the approval drawn, where its card is in
// the transcript, and its height.
const watch = page => page.evaluate(() => {
  const frames = window.waitFrames = []
  const shown = node => node.checkVisibility({ checkVisibilityCSS: true })
  const read = () => {
    requestAnimationFrame(read)
    const scroller = [...document.querySelectorAll('.chat__scroll')].find(shown)
    // Only this chat's own frames, not the other one's, once it is shown: it
    // is clipped away while it opens.
    if (!scroller?.textContent.includes('Draft part 6') || scroller.ariaHidden === 'true') return
    const top = scroller.getBoundingClientRect().top - scroller.scrollTop
    const frame = JSON.stringify([...scroller.querySelectorAll('[data-request-id="r-publish"]')].filter(shown).map(node => {
      const card = node.closest('section.owner-requests').getBoundingClientRect()
      return { top: Math.round(card.top - top), height: Math.round(card.height) }
    }))
    if (frames.at(-1) !== frame) frames.push(frame)
  }
  read()
})
const oneStillCard = async page => {
  const seen = await page.evaluate(() => window.waitFrames)
  assert.equal(seen.length, 1, `one card, one place, one size: ${seen.join(' ')}`)
  assert.equal(JSON.parse(seen[0]).length, 1, seen[0])
}
const has = (page, words) => page.waitForFunction(text => document.body.textContent.includes(text), words, { timeout: 20000 })
const pick = page => page.locator('[data-request-id="r-publish"] [role="radio"]').first().click()
const submit = page => page.evaluate(() => document.querySelector('.owner-requests .qcard__submit').click())
const changed = async page => {
  await page.evaluate(() => window.server.changed())
  await page.waitForTimeout(150)
  await settled(page)
}

const open = async (page, title, words) => {
  await page.locator('.drawer, nav, aside').getByText(title, { exact: true }).first().click()
  await page.waitForFunction(text => [...document.querySelectorAll('.chat__scroll')]
    .find(node => node.checkVisibility({ checkVisibilityCSS: true }))?.textContent.includes(text), words, { timeout: 20000 })
  await settled(page)
}

test('an approval that is waiting is still there after going to another chat and back', { skip }, async () => {
  await withPage(SIZES[1], 'approval=1', async page => {
    await pick(page)
    await page.evaluate(() => { window.turn.start('later-1') })
    await settled(page)
    await page.evaluate(() => window.turn.text('Checking the links meanwhile. '))
    await has(page, 'Checking the links meanwhile')
    await settled(page)
    await watch(page)
    await submit(page)
    await page.waitForFunction(() => window.server.state.queued.length === 1)
    await settled(page)
    await open(page, 'Other chat', 'Another reply.')
    await open(page, 'Release notes', 'Draft part 6')
    await changed(page)
    // Its turn starts while the owner is away again.
    await open(page, 'Other chat', 'Another reply.')
    await page.evaluate(() => window.turn.end())
    await page.waitForFunction(() => window.server.state.runId === 'a-answer')
    await settled(page)
    await open(page, 'Release notes', 'Draft part 6')
    await page.evaluate(() => window.turn.text('Published the notes. '))
    await has(page, 'Published the notes')
    await settled(page)
    await shot(page, 'waits-return.png')
    await oneStillCard(page)
  })
})

for (const size of SIZES) {
  test(`an approval given while a turn runs stays put until its own turn runs (${size[0]})`, { skip }, async () => {
    await withPage(size, 'approval=1', async page => {
      await pick(page)
      await page.evaluate(() => { window.turn.start('later-1') })
      await page.waitForFunction(() => window.server.state.running, null)
      await settled(page)
      await page.evaluate(() => window.turn.text('Checking the links meanwhile. '))
      await has(page, 'Checking the links meanwhile')
      await settled(page)
      await watch(page)
      await submit(page)
      await page.waitForFunction(() => window.server.state.queued.length === 1)
      await settled(page)
      // Anything that makes the chat read again, more than once.
      await changed(page)
      await changed(page)
      await shot(page, `waits-${size[0]}.png`)
      await page.evaluate(() => window.turn.end())
      await page.waitForFunction(() => window.server.state.runId === 'a-answer')
      await settled(page)
      await page.evaluate(() => window.turn.text('Published the notes. '))
      await has(page, 'Published the notes')
      await changed(page)
      await page.evaluate(() => window.turn.end())
      await settled(page)
      await shot(page, `waits-${size[0]}-answered.png`)
      await oneStillCard(page)
    })
  })
}

for (const size of SIZES) {
  test(`what a running turn writes after taking an approval goes below it (${size[0]})`, { skip }, async () => {
    await withPage(size, 'approval=1', async page => {
      await pick(page)
      await page.evaluate(() => { window.turn.start('later-1') })
      await settled(page)
      await page.evaluate(() => window.turn.text('Checking the links meanwhile. '))
      await has(page, 'Checking the links meanwhile')
      await settled(page)
      await watch(page)
      await submit(page)
      await page.waitForFunction(() => window.server.state.queued.length === 1)
      await settled(page)
      await page.evaluate(() => window.turn.take())
      await page.evaluate(() => window.turn.text('Published the notes. '))
      await has(page, 'Published the notes')
      await changed(page)
      await shot(page, `waits-${size[0]}-taken.png`)
      await oneStillCard(page)
      const order = await page.evaluate(() => {
        const card = [...document.querySelectorAll('[data-request-id="r-publish"]')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
        const list = card.closest('.chat__list')
        return ['Checking the links meanwhile', card.textContent.slice(0, 30), 'Published the notes'].map(words => list.textContent.lastIndexOf(words))
      })
      assert.ok(order[0] >= 0 && order[0] < order[1] && order[1] < order[2], `reply, approval, what follows: ${order}`)
    })
  })
}

for (const size of SIZES) {
  test(`an approval given before the turn has written anything stays put as it is taken (${size[0]})`, { skip }, async () => {
    await withPage(size, 'approval=1', async page => {
      await pick(page)
      await page.evaluate(() => { window.turn.start('later-1') })
      await settled(page)
      await submit(page)
      await page.waitForFunction(() => window.server.state.queued.length === 1)
      await settled(page)
      await watch(page)
      await page.evaluate(() => window.turn.take())
      await page.evaluate(() => window.turn.text('Published the notes. '))
      await has(page, 'Published the notes')
      await changed(page)
      await oneStillCard(page)
    })
  })
}

test('an answer that is waiting shows when the chat is opened, and stays as its turn starts', { skip }, async () => {
  await withPage(SIZES[1], 'approval=1&waiting=1', async page => {
    await has(page, 'Checking the links meanwhile')
    await settled(page)
    await watch(page)
    await changed(page)
    await page.evaluate(() => window.turn.end())
    await page.waitForFunction(() => window.server.state.runId === 'a-answer')
    await settled(page)
    await page.evaluate(() => window.turn.text('Published the notes. '))
    await has(page, 'Published the notes')
    await settled(page)
    await oneStillCard(page)
  })
})

test('a slow read asked for before Submit does not take the approval away', { skip }, async () => {
  await withPage(SIZES[1], 'approval=1', async page => {
    await open(page, 'Other chat', 'Another reply.')
    // The chat changed meanwhile, so coming back reads it whole, slowly; the
    // owner approves before that read lands.
    await page.evaluate(() => { window.server.readDelay = 1500; window.server.touch() })
    await page.locator('.drawer, nav, aside').getByText('Release notes', { exact: true }).first().click()
    await page.waitForFunction(() => [...document.querySelectorAll('[data-request-id="r-publish"]')].some(node => node.checkVisibility({ checkVisibilityCSS: true })))
    await pick(page)
    await page.waitForFunction(() => !document.querySelector('.owner-requests .qcard__submit').disabled)
    await watch(page)
    await submit(page)
    await page.waitForFunction(() => window.server.state.runId === 'a-answer')
    await page.waitForTimeout(3500)
    await settled(page)
    await oneStillCard(page)
  })
})

test('a response slower than its turn takes neither the approval nor the reply away', { skip }, async () => {
  await withPage(SIZES[1], 'approval=1', async page => {
    await pick(page)
    await settled(page)
    await watch(page)
    await page.evaluate(() => { window.server.answerDelay = 2500 })
    await submit(page)
    await page.waitForFunction(() => window.turn.attached(), null, { timeout: 20000 })
    await page.evaluate(() => window.turn.text('Published the notes. '))
    await has(page, 'Published the notes')
    await page.evaluate(() => {
      window.replyGone = 0
      const read = () => {
        if (!document.body.textContent.includes('Published the notes')) window.replyGone += 1
        requestAnimationFrame(read)
      }
      read()
    })
    await page.waitForTimeout(3000)
    await settled(page)
    assert.equal(await page.evaluate(() => window.replyGone), 0, 'the reply stays')
    await oneStillCard(page)
  })
})
