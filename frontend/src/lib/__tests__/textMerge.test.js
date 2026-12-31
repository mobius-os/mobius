/* Shared Projects files combine everyone's edits; nothing waits as a draft. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { caretIn, diffLines, lineEdits, mergeText, splitLines } from '../textMerge.js'

const base = 'a\nb\nc\nd\ne\n'

test('lines keep their endings so joining reproduces the text exactly', () => {
  for (const text of ['', 'one', 'one\n', 'a\n\nb', '\n\n']) assert.equal(splitLines(text).join(''), text)
})

test('edits to different lines are both kept', () => {
  const mine = 'a\nB\nc\nd\ne\n'
  const theirs = 'a\nb\nc\nD\ne\n'
  assert.deepEqual(mergeText(base, mine, theirs), { text: 'a\nB\nc\nD\ne\n', clashes: [] })
})

test('edits on neighbouring lines are both kept', () => {
  const merged = mergeText(base, 'a\nB\nc\nd\ne\n', 'a\nb\nC\nd\ne\n')
  assert.equal(merged.text, 'a\nB\nC\nd\ne\n')
  assert.deepEqual(merged.clashes, [])
})

test('their additions arrive around my edit', () => {
  const merged = mergeText(base, 'a\nb\nc!\nd\ne\n', 'import x\na\nb\nc\nd\ne\nend\n')
  assert.equal(merged.text, 'import x\na\nb\nc!\nd\ne\nend\n')
})

test('the same line changed by both keeps my newer typing and reports theirs', () => {
  const merged = mergeText(base, 'a\nb\nmine\nd\ne\n', 'a\nb\ntheirs\nd\ne\n')
  assert.equal(merged.text, 'a\nb\nmine\nd\ne\n')
  assert.deepEqual(merged.clashes, [{ line: 2, mine: 'mine\n', theirs: 'theirs\n' }])
})

test('for prose, lines both sides added at one place are both kept, theirs first', () => {
  const both = (from, mine, theirs) => mergeText(from, mine, theirs, { keepBothAdditions: true })
  assert.deepEqual(both(base, `${base}mine\n`, `${base}theirs\n`), { text: `${base}theirs\nmine\n`, clashes: [] })
  // Also when the last line had no line break yet, which mine still has not.
  assert.deepEqual(both('a', 'a\nmine', 'a\ntheirs'), { text: 'a\ntheirs\nmine', clashes: [] })
  assert.deepEqual(both('', 'mine', 'theirs'), { text: 'theirs\nmine', clashes: [] })
  assert.equal(both('a\r\nb', 'a\r\nb\r\nmine', 'a\r\nb\r\ntheirs').text, 'a\r\nb\r\ntheirs\r\nmine')
  // My own addition, already there with theirs after it, is not added again.
  assert.equal(both(base, `${base}mine\n`, `${base}mine\ntheirs\n`).text, `${base}mine\ntheirs\n`)
  assert.equal(both(base, `${base}in\n`, `${base}begin\n`).text, `${base}begin\nin\n`)
  // Changing the same line is still a clash, and so are additions elsewhere.
  assert.equal(both('a\n', 'mine\n', 'theirs\n').clashes.length, 1)
  assert.equal(mergeText(base, `${base}mine\n`, `${base}theirs\n`).clashes.length, 1)
})

test('identical changes on both sides are not a clash', () => {
  assert.deepEqual(mergeText(base, 'a\nX\nc\nd\ne\n', 'a\nX\nc\nd\ne\n').clashes, [])
})

test('when only one side changed, that side is the result', () => {
  assert.equal(mergeText(base, base, 'z\n').text, 'z\n')
  assert.equal(mergeText(base, 'z\n', base).text, 'z\n')
})

test('their deletion elsewhere combines with my edit', () => {
  const merged = mergeText(base, 'a\nb\nc\nd\nE\n', 'b\nc\nd\ne\n')
  assert.equal(merged.text, 'b\nc\nd\nE\n')
})

test('diff describes a minimal change', () => {
  assert.deepEqual(diffLines(splitLines(base), splitLines('a\nb\nX\nd\ne\n')), [{ start: 2, end: 3, lines: ['X\n'] }])
})

test('editor edits change only the lines that differ', () => {
  const current = 'one\ntwo\nthree\n'
  const next = 'zero\none\ntwo\nTHREE\n'
  const edits = lineEdits(current, next)
  assert.deepEqual(edits, [
    { from: 0, to: 0, insert: 'zero\n' },
    { from: 8, to: 14, insert: 'THREE\n' },
  ])
  let text = current
  for (const edit of [...edits].reverse()) text = text.slice(0, edit.from) + edit.insert + text.slice(edit.to)
  assert.equal(text, next)
})

test('random edits always merge back to a text containing both sides when apart', () => {
  const lines = Array.from({ length: 60 }, (_, i) => `line ${i}\n`)
  for (let round = 0; round < 50; round += 1) {
    const mineAt = round % 25
    const theirsAt = 30 + (round % 25)
    const mine = lines.map((line, i) => (i === mineAt ? `mine ${round}\n` : line)).join('')
    const theirs = lines.map((line, i) => (i === theirsAt ? `theirs ${round}\n` : line)).join('')
    const merged = mergeText(lines.join(''), mine, theirs)
    assert.ok(merged.text.includes(`mine ${round}\n`) && merged.text.includes(`theirs ${round}\n`))
    assert.equal(merged.clashes.length, 0)
  }
})

test('two edits to a file of very many short lines are both kept', () => {
  const lines = Array.from({ length: 200_000 }, (_, i) => `row ${i}\n`)
  const text = lines.join('')
  const merged = mergeText(text, text.replace('row 5\n', 'mine\n'), `${text}theirs\n`)
  assert.deepEqual(merged.clashes, [])
  assert.equal(merged.text, `${text.replace('row 5\n', 'mine\n')}theirs\n`)
  // All of it replaced by one side, and added to by both at one place.
  assert.equal(mergeText('a\nb\n', `${text}b\n`, 'a\nc\n').text, `${text}c\n`)
  assert.equal(mergeText('a\n', `a\n${text}`, 'a\ntheirs\n', { keepBothAdditions: true }).text, `a\ntheirs\n${text}`)
})

test('a caret stays beside the same words when the text around it changes', () => {
  const at = marked => [marked.replace('|', ''), marked.indexOf('|')]
  for (const [why, before, after] of [
    ['a line added above its line', 'a\n|b\n', 'a\nnew\n|b\n'],
    ['a line added above, far from it', 'a\nb\nc|c\n', 'new\na\nb\nc|c\n'],
    ['a line changed below', 'a|\nb\n', 'a|\nB, longer\n'],
    ['a line added at the end, after a last line without a break', 'a\nb|', 'a\nb|\nnew'],
    ['the line above changed and one was added after it, its own line without a break', 'a\nb|', 'A\nb|\nnew'],
    ['the same at the end of a longer text', 'x\na\nb b|', 'x\nA, longer\nb b|\nnew\nmore'],
    ['the line above changed and its own last line got a break', 'a\nb|', 'A\nb|\n'],
    ['the line above changed and the break after it went', 'a\nb\n|', 'A\nb|'],
    ['its own line changed before it', 'Rule 1: keep| it', 'Rule one: keep| it'],
    ['its own line changed after it', 'Rule 1|: keep it', 'Rule 1|: keep it short'],
    ['the line above went', 'a\nb\n|c', 'a\n|c'],
    ['its own line went', 'a\nb|b\nc', 'a\n|c'],
    ['nothing changed', 'a|', 'a|'],
  ]) {
    const [text, position] = at(before)
    const [next, expected] = at(after)
    assert.equal(caretIn(text, next, position), expected, why)
  }
})
