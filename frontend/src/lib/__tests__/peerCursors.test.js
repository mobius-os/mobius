import { test } from 'node:test'
import assert from 'node:assert/strict'

import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { peerCursors, showPeers } from '../../components/Projects/peerCursors.js'
import { PEER_COLORS, peerColor } from '../peerColor.js'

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
  assert.ok(PEER_COLORS.includes(peerColor('owner')))
})

// WCAG relative luminance of an `hsl(h s% l%)` colour.
function luminance(hsl) {
  const [h, s, l] = hsl.match(/[\d.]+/g).map(Number)
  const a = (s / 100) * Math.min(l / 100, 1 - l / 100)
  const channel = n => {
    const k = (n + h / 30) % 12
    const c = l / 100 - a * Math.max(-1, Math.min(k - 3, 9 - k, 1))
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  }
  return 0.2126 * channel(0) + 0.7152 * channel(8) + 0.0722 * channel(4)
}

test('white names on every person’s colour reach WCAG AA contrast for small text', () => {
  for (const color of PEER_COLORS) {
    const ratio = 1.05 / (luminance(color) + 0.05)
    assert.ok(ratio >= 4.5, `${color}: ${ratio.toFixed(2)}:1`)
  }
})

// On a phone the names once took the whole header: the actions row never
// shrank, so the file name was squeezed to nothing and Done pushed off the edge.
test('co-editors’ names give way in a narrow header, keeping the file name and Done', async () => {
  const { readFileSync } = await import('node:fs')
  const read = name => readFileSync(new URL(`../../components/Projects/${name}`, import.meta.url), 'utf8')
  const rule = (css, selector) => css.match(new RegExp(`^\\s*${selector.replace(/[.]/g, '\\.')} \\{([^}]*)\\}`, 'm'))[1]
  const projects = read('Projects.css')
  const editor = read('ProjectSourceEditor.css')
  assert.match(rule(projects, '.project-finder__pane-title'), /flex: 1 0 \d+px/)
  const actions = rule(projects, '.project-finder__pane-actions')
  assert.match(actions, /flex: 0 1 auto/)
  assert.match(actions, /min-width: 0/)
  const peers = rule(editor, '.project-source-editor__peers')
  assert.match(peers, /flex: 0 1 auto/)
  assert.match(peers, /min-width: 0/)
  assert.match(peers, /overflow: hidden/)
})
