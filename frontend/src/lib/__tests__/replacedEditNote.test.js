/* Only the person whose edit was replaced reads this note: it names what
   changed, who changed it, and how much later, in one line. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { noteLine, noteTitle } from '../replacedEditNote.js'

const note = {
  path: 'levels/level-3.json', thing: 'ghost color', kept_by: 'Tarik',
  kept_choice: 'teal', replaced_choice: 'violet',
  replaced_at: '2026-11-03T10:40:00+00:00', kept_at: '2026-11-03T10:41:05+00:00',
}

test('the note says what was replaced, by whom, and how much later', () => {
  assert.equal(noteTitle(note), 'Your ghost color in level-3.json was replaced')
  assert.equal(noteLine(note), 'Tarik changed it to teal a minute after your violet.')
})

test('a note with no description still reads plainly', () => {
  const plain = { path: 'app.js', kept_by: 'Mo', replaced_at: null, kept_at: null }
  assert.equal(noteTitle(plain), 'Your edit in app.js was replaced')
  assert.equal(noteLine(plain), 'Mo changed it after your edit.')
})
