import test from 'node:test'
import assert from 'node:assert/strict'
import { foldedHunks } from '../foldDiff.js'
import { parseUnifiedDiff } from '../../components/DiffView/parseUnifiedDiff.js'

const head = 'diff --git a/a b/a\n--- a/a\n+++ b/a\n'
// 100 lines, lines 10 and 80 changed.
const all = Array.from({ length: 100 }, (_, index) => (index === 9 || index === 79 ? `-old\n+new ${index + 1}` : ` line ${index + 1}`)).join('\n')
const [whole] = parseUnifiedDiff(`${head}@@ -1,100 +1,100 @@\n${all}\n`)
const gaps = hunks => hunks.map(hunk => hunk.gap && [hunk.gap.count, hunk.gap.first, hunk.gap.last])

test('only the lines around a change are drawn, and each gap says what it holds', () => {
  const hunks = foldedHunks(whole, { whole: true })
  assert.deepEqual(gaps(hunks), [[6, true, false], [63, false, false], [17, false, true]])
  assert.deepEqual(hunks.map(hunk => hunk.lines.length), [8, 8, 0])
  assert.equal(hunks[0].lines[0].newNo, 7)
})

test('a gap opens whole or in steps, and the whole file at once', () => {
  const [, middle] = foldedHunks(whole, { whole: true })
  const stepped = foldedHunks(whole, { whole: true, opened: [[middle.gap.from, middle.gap.from + 19]] })
  assert.deepEqual(gaps(stepped), [[6, true, false], [43, false, false], [17, false, true]])
  assert.equal(stepped[0].lines.at(-1).newNo, 33)
  assert.deepEqual(gaps(foldedHunks(whole, { whole: true, opened: [[middle.gap.from, middle.gap.to]] })), [[6, true, false], [17, false, true]])
  assert.deepEqual(gaps(foldedHunks(whole, { whole: true, showAll: true })), [null])
})

test('a diff without the whole file still says how much it leaves out', () => {
  const [file] = parseUnifiedDiff(`${head}@@ -9,2 +9,3 @@\n line 9\n+new\n line 10\n@@ -50 +51 @@\n-old\n+new\n`)
  const hunks = foldedHunks(file)
  assert.deepEqual(gaps(hunks), [[8, true, false], [39, false, false]])
  assert.equal(hunks[0].gap.from, undefined)
})

test('a new file has nothing to fold', () => {
  const [file] = parseUnifiedDiff('diff --git a/a b/a\nnew file mode 100644\n--- /dev/null\n+++ b/a\n@@ -0,0 +1,2 @@\n+one\n+two\n')
  for (const isWhole of [true, false]) assert.deepEqual(gaps(foldedHunks(file, { whole: isWhole })), [null])
})
