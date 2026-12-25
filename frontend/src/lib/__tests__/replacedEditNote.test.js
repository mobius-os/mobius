/* Only the person whose edit was replaced reads this note: it names the
   file, who changed it, how much later, and the lines it is about. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { noteLine, notePlaces, noteTitle } from '../replacedEditNote.js'

test('the note says which file, by whom, and how much later', () => {
  const note = {
    path: 'levels/level-3.json', kept_by: 'Tarik',
    replaced_at: '2026-11-03T10:40:00+00:00', kept_at: '2026-11-03T10:41:05+00:00',
  }
  assert.equal(noteTitle(note), 'Your edit in levels/level-3.json was replaced')
  assert.equal(noteLine(note), 'Tarik changed it a minute after your edit.')
})

test('a note without times still reads plainly', () => {
  const plain = { path: 'app.js', kept_by: 'Mo', replaced_at: null, kept_at: null }
  assert.equal(noteTitle(plain), 'Your edit in app.js was replaced')
  assert.equal(noteLine(plain), 'Mo changed it after your edit.')
})

test('the project’s own files are named as Settings names them', () => {
  const knowledge = { paths: { instructions: 'CLAUDE.md', memory: '.mobius/memory.md' }, skills: [{ path: '.mobius/skills/deploy/SKILL.md', name: 'deploy' }] }
  const title = (path, known) => noteTitle({ path }, known)
  assert.equal(title('CLAUDE.md', knowledge), 'Your edit in Instructions was replaced')
  assert.equal(title('.mobius/memory.md', knowledge), 'Your edit in Memory was replaced')
  assert.equal(title('.mobius/skills/deploy/SKILL.md', knowledge), 'Your edit in the deploy skill was replaced')
  // Also before Settings' list has loaded.
  assert.equal(title('AGENTS.md'), 'Your edit in Instructions was replaced')
  assert.equal(title('docs/AGENTS.md'), 'Your edit in docs/AGENTS.md was replaced')
})

test('the note quotes both texts of every place', () => {
  assert.deepEqual(notePlaces({ text: { places: [{ mine: 'Bosnian', theirs: 'English' }, { mine: 'added', theirs: '' }] } }), [
    [['Yours', 'Bosnian'], ['Theirs', 'English']],
    [['Yours', 'added'], ['Theirs', 'Removed']],
  ])
  // Nothing to quote (a picture, or a server that does not say).
  assert.deepEqual(notePlaces({ text: null }), [])
  assert.deepEqual(notePlaces({}), [])
})
