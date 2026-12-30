// The same dictation control follows the active action in the real composer.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'markdownComposer.fixture.jsx', 'dictation beside composer actions')
const { skip } = shell

function draftAtMic(editor) {
  return editor.evaluate(content => {
    const line = content.querySelector('.cm-line')
    const glyph = content.closest('.chat__input-line').querySelector('.chat__mic svg')
    const range = document.createRange()
    range.selectNodeContents(line)
    const letter = range.getBoundingClientRect()
    const count = Math.ceil((glyph.getBoundingClientRect().left - letter.left) / letter.width) + 1
    return 'l'.repeat(count)
  })
}

for (const { width, reducedMotion } of [
  { width: 1280, reducedMotion: 'no-preference' },
  { width: 390, reducedMotion: 'reduce' },
]) {
  test(`typing slides the mic without resizing or refocusing the editor (${width}px, ${reducedMotion})`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport: { width, height: 860 }, reducedMotion })
    try {
      await page.goto(`${shell.origin}/shell/?shell=1`)
      const mic = page.getByRole('button', { name: 'Voice input', exact: true })
      const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
      const send = page.locator('.chat__input-actions .chat__send')
      await mic.waitFor({ timeout: 60000 })
      await page.locator('.chat__markdown-input .cm-content:visible').first().waitFor({ timeout: 60000 })
      const form = page.locator('.chat__form:visible')
      const lane = await form.evaluate(el => ({
        width: el.getBoundingClientRect().width, pane: el.parentElement.getBoundingClientRect().width,
      }))
      assert.ok(Math.abs(lane.width - Math.min(lane.pane, width >= 1024 ? 749 : 832)) < 1,
        'the composer uses the wider ceiling when there is room and fits narrow panes')
      const before = await mic.boundingBox()
      const idleText = await editor.boundingBox()
      const original = await mic.elementHandle()
      await editor.pressSequentially('Hello')
      await send.waitFor()
      await mic.evaluate(el => Promise.all(el.getAnimations().map(anim => anim.finished.catch(() => {}))))
      const after = await mic.boundingBox()
      const next = await send.boundingBox()
      assert.equal(await mic.evaluate((el, original) => el === original, original), true)
      assert.equal(await editor.evaluate(el => document.activeElement === el), true)
      assert.equal(after.y, before.y)
      assert.equal(next.y, before.y)
      assert.equal(next.x, before.x, 'Send takes the slot that the mic vacated')
      assert.equal(after.x + after.width + 2, next.x, 'the mic moves one slot left')
      const transitions = await mic.evaluate(el => getComputedStyle(el).transitionProperty)
      for (const property of ['translate', 'opacity', 'visibility']) {
        assert.equal(transitions.split(', ').includes(property), reducedMotion === 'no-preference')
      }

      await editor.press('Shift+Enter')
      assert.equal(await page.evaluate(() => window.composerFixture.text()), 'Hello\n')
      const rowHeights = await editor.locator('.cm-line').evaluateAll(lines =>
        lines.map(line => line.getBoundingClientRect().height))
      assert.equal(rowHeights.length, 2, 'Shift+Enter creates exactly one new row')
      assert.equal(rowHeights[1], rowHeights[0], 'the empty row keeps the ordinary line height')
      await editor.press('ArrowUp')
      await editor.press('ArrowDown')
      await editor.pressSequentially('Bottom')
      assert.equal(await page.evaluate(() => window.composerFixture.text()), 'Hello\nBottom')
      const textBox = await editor.boundingBox()
      assert.equal(textBox.x, idleText.x)
      assert.equal(textBox.width, idleText.width, 'the draft keeps its full idle width')
      assert.ok(textBox.x + textBox.width > after.x, 'the mic can overlay the editor bounds')
      assert.ok(textBox.x + textBox.width <= next.x, 'Send keeps its own reserved slot')
      assert.ok(await mic.evaluate(button => {
        const { x, y, width, height } = button.getBoundingClientRect()
        return document.elementFromPoint(x + width / 2, y + height / 2)?.closest('button') === button
      }), 'the overlaid mic remains clickable')

      // Find a real text run that reaches the mic's glyph but still fits in
      // the original single row. Then move the same run to the row above.
      await editor.fill('l')
      const run = await draftAtMic(editor)
      const beforeOverlap = await editor.boundingBox()
      await editor.fill(run)
      await page.waitForFunction(() => document.querySelector('.chat__input-actions').hasAttribute('data-mic-covered'))
      const button = page.locator('.chat__mic')
      await button.waitFor({ state: 'hidden' })
      assert.equal(await button.evaluate(el => el.getBoundingClientRect().x), next.x,
        'the mic leaves by sliding behind Send')
      assert.equal((await editor.boundingBox()).height, beforeOverlap.height, 'hiding does not add a row')
      assert.equal((await editor.boundingBox()).width, idleText.width, 'hiding does not resize the draft')
      assert.equal(await editor.evaluate(el => document.activeElement === el), true)

      await editor.press('End')
      await editor.press('Shift+Enter')
      await button.waitFor({ state: 'visible' })
      assert.equal(await page.evaluate(() => window.composerFixture.text()), run + '\n',
        'a long line above an empty bottom line leaves the mic visible')
      await editor.fill(run)
      await button.waitFor({ state: 'hidden' })
      await editor.fill('short')
      await button.waitFor({ state: 'visible' })
      await button.evaluate(el => Promise.all(el.getAnimations().map(anim => anim.finished.catch(() => {}))))
      assert.equal((await button.boundingBox()).x, after.x, 'and slides back out from behind Send')

      // No dead strip: an unbroken run wraps only once the next letter would
      // no longer fit beside the visible Send disc.
      await editor.fill('l'.repeat(400))
      const room = await editor.evaluate(content => {
        const range = document.createRange()
        range.selectNodeContents(content.querySelector('.cm-line'))
        const letters = Array.from(range.getClientRects())
        const disc = document.querySelector('.chat__send')
        return disc.getBoundingClientRect().left + parseFloat(getComputedStyle(disc).borderLeftWidth)
          - Math.max(...letters.map(rect => rect.right))
      })
      assert.ok(room >= 2 && room < 10, `text runs up to Send without touching it (${room}px)`)
    } finally { await page.close() }
  })
}

test('the mic and Stop coexist while a reply is running', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 390, height: 860 } })
  try {
    await page.goto(`${shell.origin}/shell/?shell=1&sending=1&question=1`)
    const stop = page.locator('.chat__input-actions .chat__stop')
    const mic = page.getByRole('button', { name: 'Voice input', exact: true })
    await stop.waitFor({ timeout: 60000 })
    assert.equal(await mic.isEnabled(), true)
    assert.ok((await mic.boundingBox()).x < (await stop.boundingBox()).x)
    await mic.click()
    const activeMic = page.getByRole('button', { name: 'Stop recording', exact: true })
    await activeMic.waitFor()
    const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
    await page.locator('.chat__markdown-input .cm-content:visible').first().waitFor({ timeout: 60000 })
    await editor.fill('l')
    await activeMic.evaluate(el => Promise.all(el.getAnimations()
      .filter(anim => anim.playState === 'running' && anim.effect.getTiming().iterations !== Infinity)
      .map(anim => anim.finished.catch(() => {}))))
    await editor.fill(await draftAtMic(editor))
    await page.waitForFunction(() => document.querySelector('.chat__input-actions').hasAttribute('data-mic-covered'))
    assert.equal(await activeMic.isVisible(), true, 'the owner can always stop a recording')
  } finally { await page.close() }
})

for (const sending of [true, false]) {
  test(`emptying and refilling the box reverses the primary action smoothly (${sending ? 'running' : 'idle'})`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport: { width: 390, height: 860 } })
    try {
      await page.goto(`${shell.origin}/shell/?shell=1${sending ? '&sending=1' : ''}`)
      await page.locator('.chat__markdown-input .cm-content:visible').first().waitFor({ timeout: 60000 })
      const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
      await editor.fill('draft')
      await page.waitForFunction(() => getComputedStyle(document.querySelector('.chat__action-disc')).opacity === '1')
      const { same, refilled, lowest, during, away } = await page.evaluate(async sending => {
        const button = document.querySelector('.chat__send')
        const disc = button.querySelector('.chat__action-disc')
        const opacity = () => Number(getComputedStyle(disc).opacity)
        const frame = () => new Promise(requestAnimationFrame)
        const changed = () => new Promise(done => {
          const seen = new MutationObserver(() => { seen.disconnect(); done(opacity()) })
          seen.observe(button, { attributes: true, attributeFilter: ['class'] })
        })
        const away = sending ? 'chat__stop' : 'chat__action--rest'
        // A slow frame can miss the change half way, so catch it on a retry.
        for (let turn = 0; turn < 40; turn += 1) {
          const emptied = changed()
          window.composerFixture.replace('')
          await emptied
          const leftFor = button.classList.contains(away)
          while (opacity() > 0.9) await frame()
          const during = opacity()
          const next = changed()
          window.composerFixture.replace('draft')
          const refilled = await next
          let lowest = refilled
          while (opacity() < 1) { lowest = Math.min(lowest, opacity()); await frame() }
          if (during > 0.05) {
            return { same: document.querySelector('.chat__send') === button, refilled, lowest, during, away: leftFor }
          }
        }
        return {}
      }, sending)
      assert.equal(away, true, 'the emptied box shows Stop, or leaves the slot to the mic')
      assert.equal(same, true, 'Send, Stop and the empty slot are one element')
      assert.ok(refilled < 1 && refilled <= during + 0.01, `Send carries on from ${during}, it does not snap back (${refilled})`)
      assert.ok(lowest >= refilled - 0.01, `and only fills in from there (${lowest})`)
    } finally { await page.close() }
  })
}

test('a mic hidden by a long draft waits for Send to leave when the box empties', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 390, height: 860 } })
  try {
    await page.goto(`${shell.origin}/shell/?shell=1`)
    await page.locator('.chat__markdown-input .cm-content:visible').first().waitFor({ timeout: 60000 })
    const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
    await editor.fill('l')
    await page.locator('.chat__mic').evaluate(el => Promise.all(el.getAnimations().map(anim => anim.finished.catch(() => {}))))
    await editor.fill(await draftAtMic(editor))
    await page.locator('.chat__mic').waitFor({ state: 'hidden' })
    await page.waitForFunction(() => getComputedStyle(document.querySelector('.chat__action-disc')).opacity === '1')
    const overlap = await page.evaluate(async () => {
      const opacity = selector => Number(getComputedStyle(document.querySelector(selector)).opacity)
      const frame = () => new Promise(requestAnimationFrame)
      window.composerFixture.replace('')
      while (!document.querySelector('.chat__action--rest')) await frame()
      let most = 0
      while (opacity('.chat__mic') < 1) {
        most = Math.max(most, Math.min(opacity('.chat__mic'), opacity('.chat__action-disc')))
        await frame()
      }
      return most
    })
    assert.ok(overlap < 0.05, `the mic and Send are never both visible (${overlap})`)
  } finally { await page.close() }
})

test('an empty box keeps the mic beside Stop, however narrow', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 260, height: 860 } })
  try {
    await page.goto(`${shell.origin}/shell/?shell=1&sending=1`)
    await page.locator('.chat__input-actions .chat__stop').waitFor({ timeout: 60000 })
    const placeholder = page.locator('.chat__markdown-input .cm-placeholder:visible')
    await placeholder.waitFor({ timeout: 60000 })
    await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
    assert.equal(await page.locator('.chat__input-actions[data-mic-covered]').count(), 0)
    const mic = page.getByRole('button', { name: 'Voice input', exact: true })
    assert.ok(await mic.isVisible())
    const reach = await placeholder.evaluate(el => {
      const range = document.createRange()
      range.selectNodeContents(el)
      return range.getBoundingClientRect().right
    })
    assert.ok(reach > (await mic.boundingBox()).x - 24, 'the placeholder does reach the mic here')
  } finally { await page.close() }
})

test('a draft in the plain textarea hides the mic when the editor cannot load', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 390, height: 860 } })
  try {
    await page.route(/MarkdownComposer/, route => route.abort())
    await page.goto(`${shell.origin}/shell/?shell=1`)
    const textarea = page.locator('textarea.chat__input')
    const mic = page.locator('.chat__mic')
    await textarea.waitFor({ timeout: 60000 })
    assert.ok(await mic.isVisible())
    await textarea.fill('Hello')
    await mic.waitFor({ state: 'hidden' })
    await textarea.fill('')
    await mic.waitFor({ state: 'visible' })
  } finally { await page.close() }
})

for (const width of [390, 1280]) {
  test(`the row above the mic takes its own taps (${width}px)`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport: { width, height: 860 } })
    try {
      await page.goto(`${shell.origin}/shell/?shell=1`)
      const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
      await page.locator('.chat__markdown-input .cm-content:visible').first().waitFor({ timeout: 60000 })
      await editor.fill('l')
      const run = await draftAtMic(editor)
      await editor.fill(`${run}lllll\nshort`)
      await page.locator('[data-composer-tall]').waitFor()
      const mic = page.getByRole('button', { name: 'Voice input', exact: true })
      await mic.waitFor()
      await mic.evaluate(el => Promise.all(el.getAnimations().map(anim => anim.finished.catch(() => {}))))
      const hits = await mic.evaluate(button => {
        const line = document.querySelector('.cm-line')
        const range = document.createRange()
        range.selectNodeContents(line)
        const text = { ...line.getBoundingClientRect().toJSON(), right: range.getBoundingClientRect().right }
        const box = button.getBoundingClientRect()
        const x = box.x + box.width / 2
        const on = y => button.contains(document.elementFromPoint(x, y))
        const rows = []
        for (let y = text.top + 1; y < text.bottom; y += 1) rows.push(on(y))
        return { overlaps: x < text.right && box.top < text.bottom, row: rows.some(Boolean), glyph: on(box.y + box.height / 2) }
      })
      assert.deepEqual(hits, { overlaps: true, row: false, glyph: true })
    } finally { await page.close() }
  })
}

test('saving a queued message with Enter stops dictation', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 1280, height: 860 } })
  try {
    await page.goto(`${shell.origin}/shell/?shell=1&queued=1`)
    const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
    await page.locator('.chat__markdown-input .cm-content:visible').first().waitFor({ timeout: 60000 })
    await editor.fill('my draft')
    await editor.press('ArrowUp')
    await page.waitForFunction(() => window.composerFixture.text() === 'queued message')
    await page.getByRole('button', { name: 'Voice input', exact: true }).click()
    await page.getByRole('button', { name: 'Stop recording', exact: true }).waitFor()
    await editor.press('End')
    await editor.pressSequentially(' edited')
    await editor.press('Enter')
    await page.waitForFunction(() => window.composerFixture.text() === 'my draft')
    await page.getByRole('button', { name: 'Voice input', exact: true }).waitFor()
  } finally { await page.close() }
})
