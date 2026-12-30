/* The file view's text work: lines and search. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { codeRowsHtml, lineOffsets } from '../codeRows.js'
import { findInSegments } from '../textFind.js'

test('a colour that spans lines is closed and reopened, so every line stands alone', () => {
  const rows = codeRowsHtml('a <span class="hljs-comment">/* one\n\ntwo */</span> b')
    .match(/<div class="code-row".*?<\/div>/g)
  assert.equal(rows.length, 3)
  assert.match(rows[0], /data-line="1".*\/\* one<\/span><\/code>/)
  assert.match(rows[1], /data-line="2".*<span class="hljs-comment"><br><\/span>/)
  assert.match(rows[2], /data-line="3".*<code><span class="hljs-comment">two \*\/<\/span> b<\/code>/)
})

test('search crosses coloured pieces of a line but never joins two lines', () => {
  const segments = [
    { text: 'const work', block: 1 }, { text: 'space', block: 1 },
    { text: ' = Workspace', block: 1 }, { text: 'work', block: 2 }, { text: 'space', block: 3 },
  ]
  assert.deepEqual(findInSegments(segments, 'workspace'), [
    { start: [0, 6], end: [1, 5] }, { start: [2, 3], end: [2, 12] },
  ])
  assert.equal(findInSegments([{ text: 'a.b axb', block: 1 }], 'a.b').length, 1)
  assert.equal(findInSegments([{ text: 'aaaa', block: 1 }], 'a', 3).length, 3)
  assert.deepEqual(findInSegments(segments, ''), [])
})

test('several matches inside one piece keep their own places', () => {
  assert.deepEqual(findInSegments([{ text: 'xx', block: 1 }, { text: 'xx', block: 1 }], 'x')
    .map(match => [match.start, match.end]), [
    [[0, 0], [0, 1]], [[0, 1], [0, 2]], [[1, 0], [1, 1]], [[1, 1], [1, 2]],
  ])
})

test('a line knows how far in it starts, whatever is coloured', () => {
  const rows = codeRowsHtml('a\n    <span class="hljs-keyword">return</span>\n\t\tb').match(/<code[^>]*>/g)
  assert.deepEqual(rows, ['<code>', '<code style="--indent:4">', '<code style="--indent:4">'])
})

test('a line of a file too long for rows is still found, even when it is empty', () => {
  const text = 'one\n\nthree\nfour'
  const line = number => { const at = lineOffsets(text, number); return at && text.slice(...at) }
  assert.deepEqual([1, 2, 3, 4, 5].map(line), ['one\n', '\n', 'three\n', 'four', null])
  assert.equal(lineOffsets('one\n', 2), null)
})
