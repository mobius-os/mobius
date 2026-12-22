// Voice typing into a question card's answer grows the field once per new
// line and never shrinks it back mid-phrase, so the chat around it never
// bounces. The real App runs in
// Chromium over the owner-block fake backend at a phone size; IME composition
// updates stand in for Android voice typing, which rewrites its whole phrase
// on every interim result (some results shorter than the one before), and the
// geometry is read after every painted frame.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockScrolledUp.fixture.jsx', 'the mounted voice typing test')
const TRANSCRIPT = '[...document.querySelectorAll(".chat__scroll")].find(node => node.querySelector(".chat__list > li"))'
const WORDS = 'so I think the plain and friendly tone works best here but keep the product names in full and also make sure the headings stay short and readable on a phone'.split(' ')

test('Voice interim results grow the answer without shrinking it back or bouncing the chat (phone)', { skip: shell.skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=long&idle=1&carried=1`)
    await page.waitForSelector('.owner-requests-row .qcard__input', { timeout: 60000 })
    await settled(page)
    await page.tap('.owner-requests-row .qcard__input')
    await settled(page)
    await page.evaluate(`(() => {
      const scroller = ${TRANSCRIPT}
      const field = document.querySelector('.owner-requests-row .qcard__input')
      const card = field.closest('.qcard')
      const row = scroller.querySelector('[data-key="a11"]')
      window.voiceFrames = { frames: [], running: true }
      // An edit is counted as it lands, so a sample it precedes is dropped.
      let edits = 0
      field.addEventListener('input', () => { edits += 1 })
      const channel = new MessageChannel()
      // Posted from each animation frame, so it runs after that frame paints;
      // an edit that lands first is laid out but not painted yet.
      channel.port1.onmessage = ({ data }) => data === edits && window.voiceFrames.frames.push({
        row: Math.round(row.getBoundingClientRect().top),
        card: Math.round(card.getBoundingClientRect().bottom),
        field: Math.round(field.getBoundingClientRect().height),
      })
      const tick = () => {
        if (!window.voiceFrames.running) return
        channel.port2.postMessage(edits)
        requestAnimationFrame(tick)
      }
      requestAnimationFrame(tick)
    })()`)
    const cdp = await context.newCDPSession(page)
    const frames = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
    const compose = text => cdp.send('Input.imeSetComposition', { text, selectionStart: text.length, selectionEnd: text.length })
    let text = ''
    for (let i = 0; i < WORDS.length; i += 1) {
      text = WORDS.slice(0, i + 1).join(' ')
      // Every third result first mishears the last words, shorter.
      if (i % 3 === 2) { await compose(text.replace(/\S+ \S+ \S+$/, 'uh')); await frames() }
      await compose(text)
      await frames()
    }
    await cdp.send('Input.insertText', { text })
    await settled(page)
    const painted = await page.evaluate(() => { window.voiceFrames.running = false; return window.voiceFrames.frames })
    const show = painted.map(frame => `${frame.row}/${frame.card}/${frame.field}`).join(' ')

    assert.ok(painted.at(-1).field > painted[0].field + 40, `the answer grew by several lines: ${show}`)
    assert.ok(painted.every((frame, i) => i === 0 || frame.row <= painted[i - 1].row),
      `the conversation only ever moves up, as lines are added: ${show}`)
    // Each interim result replaces the whole phrase; a field that collapses
    // in between moves everything resting against it on every update.
    assert.ok(painted.every((frame, i) => i === 0 || frame.field >= painted[i - 1].field),
      `the answer never shrinks while the phrase is being rewritten: ${show}`)
  } finally {
    await context.close()
  }
})

test('A shorter final result shrinks the answer where the browser does not size fields itself', { skip: shell.skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 426, height: 860 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    await page.addInitScript(() => {
      const supports = CSS.supports.bind(CSS)
      CSS.supports = (...args) => args[0] !== 'field-sizing' && supports(...args)
    })
    await page.goto(`${shell.origin}/shell/?chat=long&idle=1&carried=1`)
    const input = page.locator('.owner-requests-row .qcard__input').first()
    await input.waitFor({ timeout: 60000 })
    await settled(page)
    await input.tap()
    const height = () => input.evaluate(field => Math.round(field.getBoundingClientRect().height))
    const oneLine = await height()
    const cdp = await context.newCDPSession(page)
    const compose = text => cdp.send('Input.imeSetComposition', { text, selectionStart: text.length, selectionEnd: text.length })
    await compose(WORDS.join(' '))
    await settled(page)
    assert.ok(await height() > oneLine + 20, 'the phrase takes several lines')
    // The last interim result is already the final text, so the value holds.
    await compose('so')
    await cdp.send('Input.insertText', { text: 'so' })
    await settled(page)
    assert.equal(await height(), oneLine)
  } finally {
    await context.close()
  }
})
