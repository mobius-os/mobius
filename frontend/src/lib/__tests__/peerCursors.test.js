import { test } from 'node:test'
import assert from 'node:assert/strict'

import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { peerCursors, showPeers } from '../../components/Projects/peerCursors.js'
import { peerColor } from '../peerColor.js'

// showPeers only dispatches an effect: drive it on a state, without a view.
function withPeers(state, peers) {
  showPeers({ dispatch: spec => { state = state.update(spec).state } }, peers)
  return state
}

function marks(state) {
  const found = []
  for (const set of state.facet(EditorView.decorations)) {
    set.between(0, state.doc.length, (from, to, value) => { found.push([from, to, value.spec.widget ? 'caret' : 'selection']) })
  }
  return found
}

test('a peer’s caret and selection show where they are and move with typing', () => {
  let state = EditorState.create({ doc: 'one\ntwo\n', extensions: [peerCursors] })
  state = withPeers(state, [{ id: 2, actor: 'member:1', name: 'Mo', anchor: 4, head: 7 }])
  assert.deepEqual(marks(state), [[4, 7, 'selection'], [7, 7, 'caret']])
  state = state.update({ changes: { from: 0, insert: 'AB' } }).state
  assert.deepEqual(marks(state), [[6, 9, 'selection'], [9, 9, 'caret']])
  state = withPeers(state, [])
  assert.deepEqual(marks(state), [])
})

test('each person keeps one colour', () => {
  assert.equal(peerColor('member:1'), peerColor('member:1'))
  assert.match(peerColor('owner'), /^hsl\(\d+ 70% 45%\)$/)
})
