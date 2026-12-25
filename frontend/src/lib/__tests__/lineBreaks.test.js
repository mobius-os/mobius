import { test } from 'node:test'
import assert from 'node:assert/strict'

import { EditorState } from '@codemirror/state'
import { exactLines, fromTextarea, lineBreakOf, toEditorText, toFileText, toTextarea } from '../lineBreaks.js'

test('each file reads as its one line-break style, or mixed', () => {
  assert.equal(lineBreakOf(''), 'lf')
  assert.equal(lineBreakOf('one line'), 'lf')
  assert.equal(lineBreakOf('a\nb\n'), 'lf')
  assert.equal(lineBreakOf('a\r\nb\r\n'), 'crlf')
  assert.equal(lineBreakOf('a\rb\r'), 'cr')
  assert.equal(lineBreakOf('a\r\nb\n'), 'mixed')
  assert.equal(lineBreakOf('a\rb\n'), 'mixed')
})

// The same detection as the server's text_sessions.line_break.
function seeded(seed) {
  let x = seed
  return () => { x = (x * 1103515245 + 12345) % 2147483648; return x / 2147483648 }
}

test('random files come back byte for byte through the editor form', () => {
  for (let seed = 1; seed <= 300; seed++) {
    const random = seeded(seed)
    const breaks = ['\n', '\r\n', '\r']
    const uniform = breaks[Math.floor(random() * 3)]
    const mixed = random() < 0.3
    const lines = Array.from({ length: Math.floor(random() * 12) }, (_, n) => `line ${n} ${'x'.repeat(Math.floor(random() * 5))}`)
    const text = lines.map(line => line + (mixed ? breaks[Math.floor(random() * 3)] : uniform)).join('')
    const style = lineBreakOf(text)
    const editorText = toEditorText(text, style)
    assert.equal(toFileText(editorText, style), text, `seed ${seed}`)
    // CodeMirror holds it as the editor would and gives the same bytes back.
    const state = EditorState.create({ doc: editorText, extensions: exactLines(style) ? [EditorState.lineSeparator.of('\n')] : [] })
    assert.equal(toFileText(state.doc.toString(), style), text, `seed ${seed}`)
  }
})

test('typing a new line in a Windows file keeps every line Windows-style', () => {
  const file = 'one\r\ntwo\r\n'
  const style = lineBreakOf(file)
  let state = EditorState.create({ doc: toEditorText(file, style) })
  state = state.update({ changes: { from: 3, insert: state.lineBreak + 'inserted' } }).state
  assert.equal(toFileText(state.doc.toString(), style), 'one\r\ninserted\r\ntwo\r\n')
})

test('a mixed file is never normalized: its \\r stay exactly where they were', () => {
  const file = 'one\r\ntwo\nthree\r\n'
  assert.equal(lineBreakOf(file), 'mixed')
  let state = EditorState.create({ doc: file, extensions: [EditorState.lineSeparator.of('\n')] })
  state = state.update({ changes: { from: file.indexOf('two') + 3, insert: '!' } }).state
  assert.equal(state.doc.toString(), 'one\r\ntwo!\nthree\r\n')
})

test('a textarea changes only the line breaks of lines typed in it', () => {
  const pick = list => list[Math.floor(Math.random() * list.length)]
  for (let round = 0; round < 300; round += 1) {
    const base = Array.from({ length: round % 7 }, (_, i) => `line ${i}${pick(['\r\n', '\n', '\r'])}`).join('') + pick(['', 'end'])
    assert.equal(fromTextarea(toTextarea(base), base), base)
  }
  assert.equal(fromTextarea('a\nB\nnew\nc\n', 'a\r\nb\nc\r\n'), 'a\r\nB\nnew\nc\r\n')
  assert.equal(fromTextarea('a\nnew\n', 'a\r\n'), 'a\r\nnew\r\n')
})
