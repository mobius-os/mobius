// Saving a long Instructions page, in Chromium (projectSettingsNotes.fixture.jsx).
// What someone else saved meanwhile is combined without a question. When a
// save fails, the reason is in view as Save is, wherever the page was scrolled.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectSettingsNotes.fixture.jsx')
const SIZES = [
  ['on a desktop', {}, { width: 1280, height: 800 }],
  ['on a phone', { compact: 1 }, { width: 390, height: 844 }],
  ['on a narrow phone', { compact: 1 }, { width: 340, height: 640 }],
]

// The page scrolled to its end, with something typed there.
async function typedAtTheEnd(query, viewport) {
  const page = await open(query, { viewport, reducedMotion: 'reduce' })
  await page.getByRole('textbox', { name: 'Instructions' }).waitFor()
  page.setDefaultTimeout(5000)
  await page.getByRole('textbox', { name: 'Instructions' }).press('Control+End')
  await page.keyboard.type('!')
  await page.evaluate(() => { const s = document.querySelector('.settings'); s.scrollTop = s.scrollHeight })
  return page
}

// Whether the whole note can be read: on screen, below Save's line, and with
// nothing drawn over it.
const inView = note => note.evaluate(node => {
  const box = node.getBoundingClientRect()
  const bar = document.querySelector('.settings-back').getBoundingClientRect()
  const over = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
  return { top: box.top >= bar.bottom - 1, near: box.top < bar.bottom + 16, bottom: box.bottom <= window.innerHeight, clear: node.contains(over) }
})
const READABLE = { top: true, near: true, bottom: true, clear: true }

// A key can land after a save took in the other change but before the page
// shows it, more so on a busy page: this one draws 40 ms late.
test('no key typed while a save is combined takes back the other change', { skip }, async () => {
  const page = await open({}, { viewport: SIZES[0][2] })
  const box = page.getByRole('textbox', { name: 'Instructions' })
  await box.press('Control+End')
  await page.keyboard.type('!')
  await page.evaluate(() => {
    window.theirs = text => `Their new rule.\n${text}`
    const { setTimeout: wait } = window
    const { postMessage: post } = MessagePort.prototype // how React schedules its drawing
    window.setTimeout = (run, ms = 0, ...args) => wait(run, ms + 40, ...args)
    MessagePort.prototype.postMessage = function late(...args) { wait(() => post.apply(this, args), 40) }
  })
  await page.keyboard.press('Control+s')
  await page.keyboard.type('x'.repeat(60), { delay: 5 })
  await page.waitForFunction(() => window.theirs === null)
  await page.waitForTimeout(300)
  const text = await box.inputValue()
  assert.ok(text.startsWith('Their new rule.\n'), text.slice(0, 80))
  assert.ok(text.endsWith(`!${'x'.repeat(60)}`), text.slice(-80))
})

for (const [where, query, viewport] of SIZES) {
  test(`a save on top of someone else's change keeps both and asks nothing, ${where}`, { skip }, async () => {
    const page = await typedAtTheEnd(query, viewport)
    await page.evaluate(() => { window.theirs = text => `${text.replace('Rule 1:', 'Rule one:')}\nTheir new rule.` })
    await page.keyboard.press('Enter')
    await page.keyboard.type('My new rule.')
    await page.getByRole('button', { name: 'Save', exact: true }).click()
    await page.getByRole('button', { name: 'Discard' }).waitFor({ state: 'detached' })
    const text = await page.getByRole('textbox', { name: 'Instructions' }).inputValue()
    for (const line of ['Rule one: keep it short.', 'Rule 120: keep it short.!', 'My new rule.', 'Their new rule.']) {
      assert.equal(text.split('\n').filter(other => other === line).length, 1, line)
    }
    assert.equal(text.split('\n').length, 122)
    assert.equal(await page.getByRole('alert').count(), 0)
  })

  test(`typing on while a save is combined goes on where the caret was, ${where}`, { skip }, async () => {
    const page = await open(query, { viewport, reducedMotion: 'reduce' })
    const box = page.getByRole('textbox', { name: 'Instructions' })
    await box.press('Control+Home')
    await page.keyboard.press('End')
    await page.keyboard.type(' a')
    // Someone else adds a line above the caret and changes one far below it.
    await page.evaluate(() => { window.slow = 50; window.theirs = text => `Their new rule.\n${text.replace('Rule 119:', 'Rule 119, changed:')}` })
    await page.keyboard.press('Control+s')
    await page.keyboard.type('bcdefghijklmnopqrstuvwxyz', { delay: 20 })
    await page.waitForFunction(() => document.querySelector('textarea').value.startsWith('Their new rule.'))
    await page.keyboard.type(', and on')
    const lines = (await box.inputValue()).split('\n')
    assert.deepEqual([lines[1], lines[119], lines[120]], [
      'Rule 1: keep it short. abcdefghijklmnopqrstuvwxyz, and on', 'Rule 119, changed: keep it short.', 'Rule 120: keep it short.',
    ])
    assert.ok(await box.evaluate(node => node.getBoundingClientRect().top > -200), 'the page did not jump to its end')
  })

  test(`a refused save says why in view of a page scrolled to its end, ${where}`, { skip }, async () => {
    for (const [answer, says] of [['error', 'The disk is full.'], ['drop', 'Your text is still here']]) {
      const page = await typedAtTheEnd(query, viewport)
      await page.evaluate(value => { window.answer = value }, answer)
      await page.getByRole('button', { name: 'Save', exact: true }).click()
      const note = page.getByRole('alert').filter({ hasText: says })
      await note.waitFor()
      assert.deepEqual(await inView(note), READABLE, answer)
      await page.context().close()
    }
  })

  test(`a file removed while it was edited says so in the same place, ${where}`, { skip }, async () => {
    const page = await typedAtTheEnd(query, viewport)
    await page.evaluate(() => window.removeFile())
    const note = page.getByRole('status').filter({ hasText: 'This file was removed' })
    await note.waitFor()
    assert.deepEqual(await inView(note), READABLE)
    await note.getByRole('button', { name: 'Save as a new file here' }).click()
    await note.waitFor({ state: 'detached' })
  })
}
