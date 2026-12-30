// Open questions that arrive at the end of a reply while the owner is at the
// bottom, or are left open by an answer there: the reply's text stays exactly where it is, the questions wait below
// it, and going to them (the button, a scroll) makes them part of the tail
// again (contract R0, "Keep the text still"). The real App runs in Chromium over
// ownerBlockSubmit.fixture.jsx (questions left open by an answer) and
// ownerBlockScrolledUp.fixture.jsx (a new question).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'
import { SIZES, submitPages } from './ownerBlockSubmitPage.js'

const shell = await mountedShell(url => (url.includes('chat=long') ? 'ownerBlockScrolledUp.fixture.jsx' : 'ownerBlockSubmit.fixture.jsx'), 'the mounted question-arrival test')
const { skip } = shell
const openAndAnswer = submitPages(shell)
const REPLY = 'Publishing the notes now'

// Every frame until `stop`: where the reply's text is on screen, and whether
// the questions are open.
const watch = (page, text = REPLY) => page.evaluate(text => {
  window.arrival = { frames: [], running: true }
  const tick = () => {
    if (!window.arrival.running) return
    const line = [...document.querySelectorAll('.chat__reply .chat__text')].find(node => node.textContent.includes(text))
    const scroller = line?.closest('.chat__scroll')
    window.arrival.frames.push({
      top: line ? Math.round(line.getBoundingClientRect().top * 10) / 10 : null,
      open: !!document.querySelector('.owner-requests-row:not(.owner-requests-row--aside) [data-request-id]'),
      gap: scroller ? Math.round(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) : null,
    })
    requestAnimationFrame(tick)
  }
  tick()
}, text)
const stop = page => page.evaluate(() => { window.arrival.running = false; return window.arrival.frames })
const runs = frames => frames.map(f => JSON.stringify(f)).filter((f, i, all) => f !== all[i - 1]).join('\n')

// The questions came while watched, and stayed.
const still = frames => {
  const tops = frames.map(frame => frame.top)
  assert.ok(frames.at(-1).open && !frames[0].open, `the questions arrived: ${runs(frames)}`)
  assert.ok(Math.max(...tops) - Math.min(...tops) <= 1, `the text never moves:\n${runs(frames)}`)
}

// One answer sent, its reply written and followed at the bottom, then the
// turn ends; the two questions left open stepped aside for it and come back below it.
async function questionsWait(page) {
  await openAndAnswer(page, `delay=150&start=300&script=text@900`, { every: false, follow: true })
  await page.evaluate(() => document.querySelector('.owner-requests-row .qcard__submit').click())
  await page.waitForFunction(text => document.body.textContent.includes(text), REPLY, { timeout: 20000 })
  await settled(page)
  await watch(page)
  await settled(page)
  await page.evaluate(() => { window.eventLag = 100; return window.endTurn() })
  await page.waitForFunction(() => !document.querySelector('.chat__stop'), null, { timeout: 20000 })
  await settled(page)
  await page.waitForTimeout(600)
  return stop(page)
}

for (const [device, viewport, mobile] of SIZES) {
  test(`questions left open below a followed reply leave its text where it is as it ends (${device})`, { skip }, async () => {
    const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile })
    try {
      const page = await context.newPage()
      const frames = await questionsWait(page)
      still(frames)
      assert.ok(frames.at(-1).gap > 40, `the questions reach below the view: ${runs(frames)}`)
      await page.getByRole('button', { name: 'Jump to the latest message' }).waitFor({ state: 'visible', timeout: 5000 })
    } finally { await context.close() }
  })
}

// A long reply that fills the screen, followed at the bottom by a reader who
// scrolled there, ending with a question.
const HELD = 'the last line of the summary.'
const scroller = page => page.locator('.chat__scroll:visible')
const question = page => page.locator('.owner-requests-row [data-request-id="r-publish"]')
const place = page => scroller(page).evaluate(node => ({
  gap: Math.round(node.scrollHeight - node.clientHeight - node.scrollTop), top: node.scrollTop, mode: node.dataset.scrollMode,
}))
// The turn ends with a new question, each state between the server's events held
// on screen. The question is first drawn open: never folded, as one the chat
// set aside is.
async function endAsking(page) {
  await page.evaluate(() => {
    window.eventLag = 100
    window.foldedLines = 0
    new MutationObserver(() => { window.foldedLines += document.querySelectorAll('.owner-requests-row--aside').length })
      .observe(document.body, { subtree: true, childList: true })
    window.turn.ask('publish')
    return window.turn.end()
  })
  assert.equal(await page.evaluate(() => window.foldedLines), 0, 'the new question is never drawn as a folded line')
}
async function longReplyAsks(context) {
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${shell.origin}/shell/?chat=long&saved=1`)
  await page.waitForFunction(() => document.querySelector('[data-key="a11"]'), null, { timeout: 60000 })
  await settled(page)
  const box = await scroller(page).boundingBox()
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.wheel(0, 9000)
  await settled(page)
  await page.evaluate(end => window.turn.text(`${'More of the summary follows here, sentence after sentence. '.repeat(40)}This is ${end}`), HELD)
  await page.waitForFunction(text => document.body.textContent.includes(text), HELD, { timeout: 20000 })
  await settled(page)
  assert.ok((await place(page)).gap <= 1, 'the reader follows the reply')
  await watch(page, HELD)
  await endAsking(page)
  await question(page).waitFor({ timeout: 20000 })
  await settled(page)
  still(await stop(page))
  return page
}
const phone = { viewport: SIZES[0][1], deviceScaleFactor: 1, isMobile: true, hasTouch: true }

test('a question below a reply that fills the screen waits there, and its button goes to it', { skip }, async () => {
  const context = await shell.browser.newContext(phone)
  try {
    const page = await longReplyAsks(context)
    await page.getByRole('button', { name: 'Question waiting in chat — tap to view' }).tap()
    await settled(page)
    const { top, bottom } = await question(page).evaluate(node => node.getBoundingClientRect())
    assert.ok(top >= 0 && bottom <= SIZES[0][1].height, `the question is on screen: ${top}-${bottom}`)
  } finally { await context.close() }
})

test('once the reader scrolls down to the question it is part of the bottom again', { skip }, async () => {
  const context = await shell.browser.newContext(phone)
  try {
    const page = await longReplyAsks(context)
    await page.mouse.wheel(0, 2000)
    await settled(page)
    assert.deepEqual([(await place(page)).gap, (await place(page)).mode], [0, 'FOLLOW_BOTTOM'])
    await page.waitForTimeout(400)
    await page.setViewportSize({ width: 390, height: 540 })
    await settled(page)
    assert.ok((await place(page)).gap <= 1, 'the keyboard lifts the question with the bottom')
  } finally { await context.close() }
})

test('writing while a question waits below keeps the reply’s end above the message box, and the message goes to the top', { skip }, async () => {
  const context = await shell.browser.newContext(phone)
  try {
    const page = await longReplyAsks(context)
    const lineEnd = () => page.evaluate(text => {
      const line = [...document.querySelectorAll('.chat__reply .chat__text')].find(node => node.textContent.includes(text))
      const foot = [...document.querySelectorAll('.chat__foot')].find(node => node.offsetParent)
      return Math.round(foot.getBoundingClientRect().top - line.getBoundingClientRect().bottom)
    }, HELD)
    const before = await lineEnd()
    await page.locator('.chat__editor-content:visible').tap()
    await page.setViewportSize({ width: 390, height: 540 })
    await settled(page)
    assert.ok(Math.abs(await lineEnd() - before) <= 1, `lifted with the keyboard: ${before} to ${await lineEnd()}`)
    await page.locator('.chat__editor-content:visible').fill('Hold that until Monday, please.')
    await settled(page)
    await page.locator('.chat__send:visible').tap()
    await page.waitForFunction(() => [...document.querySelectorAll('.chat__msg--user')].at(-1)?.textContent.includes('Hold that until Monday'))
    await settled(page)
    await page.setViewportSize({ width: 390, height: 844 })
    await settled(page)
    const top = await scroller(page).evaluate(node => [...node.querySelectorAll('.chat__msg--user')].at(-1).getBoundingClientRect().top - node.getBoundingClientRect().top)
    assert.ok(top >= 0 && top <= 24, `the sent message is at the top: ${top}, ${JSON.stringify(await place(page))}`)
  } finally { await context.close() }
})

test('a question below the short reply to a message just sent leaves the message at the top', { skip }, async () => {
  const context = await shell.browser.newContext(phone)
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=long&idle=1&saved=1`)
    await page.waitForFunction(() => document.querySelector('[data-key="a11"]'), null, { timeout: 60000 })
    await settled(page)
    await page.locator('.chat__editor-content:visible').fill('Please write the summary.')
    await page.mouse.move(200, 400)
    await page.mouse.wheel(0, 9000)
    await settled(page)
    await page.locator('.chat__send:visible').tap()
    await page.waitForFunction(() => document.body.textContent.includes('Here is the summary section.'), null, { timeout: 20000 })
    await page.evaluate(end => window.turn.text(`${'A little more of it. '.repeat(16)}This is ${end}`), HELD)
    await page.waitForFunction(text => document.body.textContent.includes(text), HELD, { timeout: 20000 })
    await settled(page)
    assert.equal((await place(page)).mode, 'PIN_USER_MSG')
    await watch(page, HELD)
    await endAsking(page)
    await question(page).waitFor({ timeout: 20000 })
    await settled(page)
    await page.waitForTimeout(400)
    const frames = await stop(page)
    still(frames)
    assert.ok(frames.at(-1).gap > 40, `the question reaches below the view: ${runs(frames)}`)
  } finally { await context.close() }
})
