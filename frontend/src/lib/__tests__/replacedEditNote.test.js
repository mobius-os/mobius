/* Only the person whose edit was replaced reads this note: it names the
   file, who changed it, and how much later, in one line. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { noteLine, noteTitle } from '../replacedEditNote.js'

test('the note says which file, by whom, and how much later', () => {
  const note = {
    path: 'levels/level-3.json', kept_by: 'Tarik',
    replaced_at: '2026-11-03T10:40:00+00:00', kept_at: '2026-11-03T10:41:05+00:00',
  }
  assert.equal(noteTitle(note), 'Your edit in level-3.json was replaced')
  assert.equal(noteLine(note), 'Tarik changed it a minute after your edit.')
})

test('a note without times still reads plainly', () => {
  const plain = { path: 'app.js', kept_by: 'Mo', replaced_at: null, kept_at: null }
  assert.equal(noteTitle(plain), 'Your edit in app.js was replaced')
  assert.equal(noteLine(plain), 'Mo changed it after your edit.')
})
