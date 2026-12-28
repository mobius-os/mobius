// A selection the browser makes itself survives a co-editor's update, in
// Chromium with two real Projects editors (projectLiveSelection.fixture.js).
// CodeMirror reads such a selection (touch handles, the context menu's Select
// all, assistive technology, Playwright's fill) only when the browser's
// selectionchange event arrives, a task later. A collaborator's cursor or edit
// landing in between used to put the old caret back, so typing went in front
// of the text instead of replacing it.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectLiveSelection.fixture.js')

async function openEditors() {
  const page = await open()
  page.setDefaultTimeout(5000)
  const fixture = (fn, ...args) => page.evaluate(([name, rest]) => window.liveFixture[name](...rest), [fn, args])
  // Both joined: each shows the other's caret.
  await page.waitForFunction(() => ['Alice', 'Bob'].every(name => window.liveFixture?.peerCarets(name) === 1))
  return { page, fixture }
}

// Focus Alice's editor and select all of it the way the browser does, then,
// in the same task and so before the browser reports the new selection, hand
// over what Bob's session sent meanwhile. `range` is how Playwright's fill
// selects; `command` is the context menu's Select all.
const selectAllAsBobArrives = (page, how) => page.getByRole('textbox', { name: 'Alice edits notes.txt' }).evaluate((content, how) => {
  content.focus()
  if (how === 'command') document.execCommand('selectAll')
  else {
    const range = document.createRange()
    range.selectNodeContents(content)
    getSelection().removeAllRanges()
    getSelection().addRange(range)
  }
  window.liveFixture.deliver('Alice')
}, how)

test('typing over a selection replaces it when a co-editor’s caret moves at that moment', { skip }, async () => {
  const { page, fixture } = await openEditors()
  await fixture('hold', 'Alice')
  await fixture('moveCaret', 'Bob', 5)
  await page.waitForFunction(() => window.liveFixture.waiting('Alice').includes('peers'))
  await selectAllAsBobArrives(page, 'range')
  await page.keyboard.insertText('Alice live edit')
  assert.equal(await fixture('text', 'Alice'), 'Alice live edit')
  await page.waitForFunction(() => window.liveFixture.server() === 'Alice live edit')
  await page.waitForFunction(() => window.liveFixture.text('Bob') === 'Alice live edit')
})

test('typing over a selection replaces it when a co-editor’s edit arrives at that moment', { skip }, async () => {
  const { page, fixture } = await openEditors()
  await fixture('hold', 'Alice')
  await page.getByRole('textbox', { name: 'Bob edits notes.txt' }).focus()
  await page.keyboard.press('End')
  await page.keyboard.insertText('!')
  await page.waitForFunction(() => window.liveFixture.waiting('Alice').includes('updates'))
  await selectAllAsBobArrives(page, 'command')
  await page.keyboard.insertText('Alice live edit')
  // Bob's addition came after what Alice selected, so it stays.
  assert.equal(await fixture('text', 'Alice'), 'Alice live edit!')
  await page.waitForFunction(() => window.liveFixture.text('Bob') === 'Alice live edit!')
})
