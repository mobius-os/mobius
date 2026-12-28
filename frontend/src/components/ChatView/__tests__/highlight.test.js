import { test } from 'node:test'
import assert from 'node:assert/strict'

import { highlightSync, whenHighlighterReady } from '../markdown/highlight.js'

test('syntax highlighter stays unloaded until the first code block', async () => {
  const code = 'const answer = 42'

  assert.equal(highlightSync(code, 'javascript'), null)

  await whenHighlighterReady()
  assert.match(highlightSync(code, 'javascript'), /hljs-keyword/)
})
