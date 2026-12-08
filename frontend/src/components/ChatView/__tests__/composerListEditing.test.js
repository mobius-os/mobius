/** List editing in the composer: a new line continues the list the way familiar editors do. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EditorState } from '@codemirror/state'
import { ensureSyntaxTree } from '@codemirror/language'
import { composerEditingKeymap, composerMarkdownLanguage } from '../composerMarkdown.js'

/** Run one binding on `text` with the caret at `|`; return the result with its caret, or null when the binding declines. */
function press(binding, source) {
  const caret = source.indexOf('|')
  let state = EditorState.create({
    doc: source.replace('|', ''), selection: { anchor: caret },
    extensions: [composerMarkdownLanguage],
  })
  ensureSyntaxTree(state, state.doc.length)
  const view = { get state() { return state }, dispatch(tr) { state = tr.state } }
  const handled = binding(view)
  if (!handled) return null
  const text = state.doc.toString()
  const head = state.selection.main.head
  return `${text.slice(0, head)}|${text.slice(head)}`
}
const enter = composerEditingKeymap.find(binding => binding.key === 'Enter')
const shiftEnter = view => enter.shift(view)
const touchEnter = view => enter.run(view)
const backspace = view => composerEditingKeymap.find(binding => binding.key === 'Backspace').run(view)

test('Shift+Enter in a list item starts the next item with the same marker', () => {
  assert.equal(press(shiftEnter, '- one|'), '- one\n- |')
  assert.equal(press(shiftEnter, '* one|'), '* one\n* |')
  assert.equal(press(shiftEnter, '- [ ] task|'), '- [ ] task\n- [ ] |')
  assert.equal(press(shiftEnter, '- spl|it'), '- spl\n- |it', 'the text after the caret moves to the new item')
})

test('a numbered list increments and renumbers the items after it', () => {
  assert.equal(press(shiftEnter, '1. one|\n2. two'), '1. one\n2. |\n3. two')
  assert.equal(press(shiftEnter, '9) nine|'), '9) nine\n10) |')
})

test('nested items keep their indentation', () => {
  assert.equal(press(shiftEnter, '- top\n  - nested|'), '- top\n  - nested\n  - |')
})

test('Shift+Enter on an empty item removes its marker and ends the list', () => {
  assert.equal(press(shiftEnter, '- one\n- |'), '- one\n\n|')
  assert.equal(press(shiftEnter, '1. one\n2. |'), '1. one\n\n|')
  assert.equal(press(shiftEnter, '- one\n  - |'), '- one\n- |', 'an empty nested item moves out one level')
  assert.equal(press(shiftEnter, '- |'), '|', 'a lone empty item just loses its marker')
  assert.equal(press(shiftEnter, '- [ ] one\n- [ ] |'), '- [ ] one\n\n|', 'an empty task item ends the list too')
})

test('text typed after ending a list is not part of the list', () => {
  // A line directly under an item is that item's lazy continuation in Markdown.
  const ended = press(shiftEnter, '- one\n- |').replace('|', 'after')
  const state = EditorState.create({ doc: ended, extensions: [composerMarkdownLanguage] })
  const tree = ensureSyntaxTree(state, state.doc.length)
  assert.deepEqual(tree.topNode.getChildren('Paragraph').map(node => state.sliceDoc(node.from, node.to)), ['after'])
})

test('outside a list a new line stays a plain newline', () => {
  // Declining hands Shift+Enter to the default newline command.
  assert.equal(press(shiftEnter, 'plain text|'), null)
  assert.equal(press(shiftEnter, '> quoted|'), null)
  assert.equal(press(shiftEnter, '# Heading|'), null)
})

test('on touch, where Enter is the newline key, Enter continues a list too', () => {
  assert.equal(press(touchEnter, '- one|'), '- one\n- |')
  assert.equal(press(touchEnter, 'plain|'), null)
})

test('Backspace right after a marker removes the marker', () => {
  assert.equal(press(backspace, '- |item'), '|item')
  assert.equal(press(backspace, '- it|em'), null, 'inside the text Backspace deletes a character')
  assert.equal(press(backspace, 'plain|'), null)
})

const tab = view => composerEditingKeymap.find(binding => binding.key === 'Tab').run(view)
const shiftTab = view => composerEditingKeymap.find(binding => binding.key === 'Tab').shift(view)

test('Tab nests a list item under the one above at its content column, numbered items restarting at 1', () => {
  assert.equal(press(tab, '- one\n- two|'), '- one\n  - two|')
  assert.equal(press(tab, '1. one\n2. two|'), '1. one\n   1. two|')
  assert.equal(press(tab, '1. one\n   1. a\n2. b|'), '1. one\n   1. a\n   2. b|')
})

test('Shift+Tab moves a nested item out one level, numbered after its parent', () => {
  assert.equal(press(shiftTab, '- one\n  - two|'), '- one\n- two|')
  assert.equal(press(shiftTab, '1. one\n   1. two|'), '1. one\n2. two|')
})

test('Tab is claimed inside a list even when the item cannot move, and declines outside lists', () => {
  assert.equal(press(tab, '- only|'), '- only|')
  assert.equal(press(shiftTab, '- top|'), '- top|')
  assert.equal(press(tab, 'plain text|'), null)
  assert.equal(press(shiftTab, 'plain text|'), null)
})

test('Tab and Shift+Tab renumber the numbered lists the item leaves and joins', () => {
  assert.equal(press(tab, '1. one\n2. two|\n3. three'), '1. one\n   1. two|\n2. three')
  assert.equal(press(shiftTab, '1. one\n   1. a|\n2. b'), '1. one\n2. a|\n3. b')
  assert.equal(press(shiftTab, '1. a\n   1. b|\n   2. c\n   3. d'), '1. a\n2. b|\n   1. c\n   2. d', 'later siblings become its own sublist, starting at 1')
  assert.equal(press(shiftTab, '1. a\n   3) b|\n   4) c'), '1. a\n2) b|\n   1) c')
})

test('Tab and Shift+Tab move an item together with its nested items', () => {
  assert.equal(press(tab, '- a\n- b|\n  - c'), '- a\n  - b|\n    - c')
  assert.equal(press(shiftTab, '- a\n  - b|\n    - c'), '- a\n- b|\n  - c')
})

const deleteKey = view => composerEditingKeymap.find(binding => binding.key === 'Delete').run(view)

test('Backspace and Delete beside rendered formatting remove visible text, never a hidden mark', () => {
  assert.equal(press(backspace, 'say **bold**|'), 'say **bol**|')
  assert.equal(press(deleteKey, 'say |**bold**'), 'say |**old**')
  assert.equal(press(backspace, 'say **b**|'), 'say |', 'the last visible character takes its marks with it')
  assert.equal(press(deleteKey, '|~~s~~ next'), '| next')
  assert.equal(press(backspace, '[a](https://example.com)|'), '|')
  // Only the emptied construct goes; an adjacent one keeps its marks.
  assert.equal(press(backspace, '**a**_b_|'), '**a**|')
  assert.equal(press(deleteKey, '|**a**_b_'), '|_b_')
  assert.equal(press(backspace, '[a](u)[b](v)|'), '[a](u)|')
  assert.equal(press(deleteKey, '|[a](u)[b](v)'), '|[b](v)')
  assert.equal(press(backspace, '`a`**b**|'), '`a`|')
  assert.equal(press(backspace, '**_a_**|'), '|', 'nested constructs wrapping only that character go together')
  assert.equal(press(backspace, '**_ab_**|'), '**_a_**|')
  assert.equal(press(backspace, 'plain|'), null, 'away from formatting the default deletion runs')
  assert.equal(press(deleteKey, '|plain'), null)
})

test('deleting an escaped character removes its hidden backslash with it', () => {
  assert.equal(press(backspace, '\\-| one'), '| one', 'a pasted escaped list marker')
  assert.equal(press(deleteKey, '|\\*x'), '|x')
  assert.equal(press(backspace, 'a \\*|b'), 'a |b')
  assert.equal(press(deleteKey, 'a|\\*'), 'a|')
  assert.equal(press(backspace, '\\*x|'), null, 'other characters delete normally')
})

