/* Finished code blocks are highlighted and sanitised once per (language, code)
   and served from a bounded cache; untagged blocks stay plain. Node has no DOM, so
   DOMPurify cannot sanitise here and passes HTML through;
   streamingMarkdownRender.test covers the sanitiser wiring. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import DOMPurify from 'dompurify'
import {
  clearSettledCodeHtml,
  highlightSync,
  liveCodeHtml,
  settledCodeHtml,
  whenHighlighterReady,
} from '../markdown/highlight.js'
import { createRenderCache } from '../markdown/renderCache.js'

DOMPurify.sanitize ??= html => html
const hljs = await whenHighlighterReady()
const original = { highlight: hljs.highlight, highlightAuto: hljs.highlightAuto }
const calls = { highlight: [], highlightAuto: [] }
hljs.highlight = (code, options) => {
  calls.highlight.push(code.length)
  return original.highlight(code, options)
}
hljs.highlightAuto = (code, subset) => {
  calls.highlightAuto.push(code.length)
  return original.highlightAuto(code, subset)
}
function resetCalls() {
  calls.highlight.length = 0
  calls.highlightAuto.length = 0
  clearSettledCodeHtml()
}

test('an unchanged finished block is highlighted once, then served from the cache', () => {
  resetCalls()
  const code = 'const answer = 42\nconsole.log(answer)'
  const first = settledCodeHtml(code, 'javascript')
  const again = settledCodeHtml(code, 'javascript')
  assert.equal(again, first)
  assert.equal(calls.highlight.length, 1, 'the second read is a cache hit')
  assert.match(first, /hljs-keyword/)
})

test('cached block HTML is identical to the uncached highlight', () => {
  resetCalls()
  for (const [code, lang] of [
    ['SELECT id FROM chats WHERE id = 1;', 'sql'],
    ['echo "$HOME" && ls -la', 'bash'],
    ['{"a": [1, 2, {"b": null}]}', ''],
  ]) {
    const uncached = highlightSync(code, lang)
    assert.equal(settledCodeHtml(code, lang), uncached, `${lang || 'untagged'} first read`)
    assert.equal(settledCodeHtml(code, lang), uncached, `${lang || 'untagged'} cached read`)
    assert.equal(liveCodeHtml(code, lang), uncached, `${lang || 'untagged'} live highlight`)
  }
})

test('the same code under a different language is a different cache entry', () => {
  resetCalls()
  const code = 'x = 1'
  assert.notEqual(settledCodeHtml(code, 'python'), null)
  settledCodeHtml(code, 'bash')
  assert.equal(calls.highlight.length, 2)
})

test('a block with no language it can name stays plain, finished or streaming', () => {
  const message = 'Please review these, all updated since your last review:\nhttps://example.com/a/pull/17 & <b>'
  const plain = message.replace('&', '&amp;').replace('<b>', '&lt;b&gt;')
  for (const lang of ['', 'text', 'nonesuch']) {
    resetCalls()
    assert.equal(settledCodeHtml(message, lang), plain, `finished ${lang}`)
    assert.equal(liveCodeHtml(message, lang), plain, `streaming ${lang}`)
    assert.equal(calls.highlight.length, 0, 'no grammar runs over it')
  }
})

test('the render cache evicts the least recently used entry past its entry limit', () => {
  const cache = createRenderCache({ maxEntries: 2, maxChars: 1000 })
  let computed = 0
  const read = key => cache.read(key, () => { computed += 1; return `<${key}>` })
  read('a')
  read('b')
  read('a')
  read('c')
  assert.equal(cache.size, 2)
  computed = 0
  read('a')
  assert.equal(computed, 0, 'a was used recently and stays')
  read('b')
  assert.equal(computed, 1, 'b was least recently used and was evicted')
})

test('the render cache stays within its character budget and skips oversized entries', () => {
  const cache = createRenderCache({ maxEntries: 100, maxChars: 20 })
  cache.read('k1', () => '1234567890')
  cache.read('k2', () => '1234567890')
  assert.equal(cache.size, 1, 'two 12-character entries do not fit in 20 characters')
  let computed = 0
  const huge = 'x'.repeat(100)
  assert.equal(cache.read('big', () => { computed += 1; return huge }), huge)
  assert.equal(cache.read('big', () => { computed += 1; return huge }), huge)
  assert.equal(computed, 2, 'an entry over the whole budget is returned but never kept')
  assert.equal(cache.size, 1, 'and it never evicts what fits')
})

test('a highlighter that is not ready yet is not cached as a miss', () => {
  const cache = createRenderCache({ maxEntries: 4, maxChars: 100 })
  assert.equal(cache.read('k', () => null), null)
  assert.equal(cache.read('k', () => 'ready'), 'ready')
})
