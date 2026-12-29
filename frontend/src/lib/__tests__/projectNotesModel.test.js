// How a project's notes are listed, dated and linked on its Memory page.
import test from 'node:test'
import assert from 'node:assert/strict'
import { noteBody, noteDate, notesAround, notesModel, sortedNotes, withNoteLinks } from '../../components/Projects/notes/notesModel.js'

const node = (id, type, extra = {}) => ({ id, type, title: id, path: `.mobius/memory/${id}.md`, description: '', topics: [], updated: '', ...extra })
const DATA = {
  nodes: [
    node('.overview', 'overview', { path: '.mobius/memory.md' }), node('water', 'topic'),
    node('old', 'note', { topics: ['water'], updated: '2026-01-01' }), node('new-rule', 'note', { topics: ['water'], updated: '2026-02-01', title: 'New [rule]' }),
    node('loose', 'note', { description: 'about water' }),
  ],
  edges: [{ source: 'water', target: 'old' }, { source: 'old', target: 'new-rule' }],
}
const ids = notes => notes.map(note => note.id)

test('rows sort by title, links or date, and a note wears its topic’s colour', () => {
  const model = notesModel(DATA)
  assert.deepEqual(ids(sortedNotes(model, 'title', false)), ['.overview', 'loose', 'new-rule', 'old', 'water'])
  assert.deepEqual(ids(sortedNotes(model, 'links', true)), ['old', 'new-rule', 'water', '.overview', 'loose'])
  assert.deepEqual(ids(sortedNotes(model, 'updated', true)).slice(0, 2), ['new-rule', 'old'])
  assert.equal(model.byId.get('old').color, model.topics[0].color)
  assert.equal(model.byId.get('loose').color, null)
  assert.equal(model.byId.get('water').color, model.topics[0].color)
  assert.notEqual(model.byId.get('.overview').color, model.topics[0].color)
})

test('a note’s own graph reaches as many links away as asked', () => {
  const model = notesModel(DATA)
  assert.deepEqual(ids(notesAround(model, 'water', 1).nodes), ['water', 'old'])
  const wider = notesAround(model, 'water', 2)
  assert.deepEqual(ids(wider.nodes), ['water', 'old', 'new-rule'])
  assert.equal(wider.links.length, 2)
})

test('a removed note stays while it has unsaved text', () => {
  const model = notesModel(DATA, ['.mobius/memory/gone.md', '.mobius/memory/old.md'])
  assert.equal(model.nodes.length, 6)
  assert.match(model.byId.get('gone').description, /removed or renamed/)
})

test('links name their note, however they are written; one to nowhere is text', () => {
  const linked = withNoteLinks('[[New rule]], [[old.md|that one]], [[nowhere]]', notesModel(DATA))
  assert.equal(linked, '[New \\[rule\\]](#note-new-rule), [that one](#note-old), nowhere')
})

test('a note is shown without its frontmatter or a heading that repeats its title', () => {
  assert.equal(noteBody('---\ntitle: A\n---\n\n# A\n\nText.\n', 'A'), 'Text.')
  assert.equal(noteBody('# B\n\nText.', 'A'), '# B\n\nText.')
})

test('dates are told in days for a week', () => {
  const now = Date.parse('2026-06-20T10:00:00Z')
  assert.deepEqual(['2026-06-20', '2026-06-19', '2026-06-15', '2026-05-01', 'soon'].map(day => noteDate(day, now)), ['Today', 'Yesterday', '5 days ago', '1 May 2026', ''])
})
