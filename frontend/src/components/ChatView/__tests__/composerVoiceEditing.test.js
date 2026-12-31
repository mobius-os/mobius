import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const inputBarSrc = readFileSync(new URL('../ChatInputBar.jsx', import.meta.url), 'utf8')
const editorSrc = readFileSync(new URL('../MarkdownComposer.jsx', import.meta.url), 'utf8')
const chatViewSrc = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')

// The behaviour itself runs in hooks/__tests__/composerDictation.test.js.
test('ChatView lets dictation hear every text the box is given', () => {
  assert.match(chatViewSrc, /useComposerDraftState\(\{[^}]*dictationRef \}\)/)
  assert.match(chatViewSrc, /dictationRef\.current = acceptEdit/)
})

test('the box accepts an edit before scroll ownership changes', () => {
  assert.ok(
    editorSrc.indexOf('props.current.onChange?.(transactions.at(-1).state.doc.toString())')
      < editorSrc.indexOf("props.current.onInputIntent?.({ type: 'input'"),
  )
})

test('accepting a slash command places the caret after the controlled value commits', () => {
  const handler = inputBarSrc.match(/function acceptSlashCommand\(command\) \{[\s\S]*?\n  \}/)?.[0] || ''
  assert.match(handler, /requestAnimationFrame\(\(\) => placeCaretAtTextEnd\(inputRef\?\.current\)\)/)
})
