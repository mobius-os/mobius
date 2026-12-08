/* A streamed answer re-lexes only its unfinished tail (createAppendTokenizer).
   The contract is exact equality with a whole-text lex at every frame,
   including the inputs where a later line reaches back into earlier blocks. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createAppendTokenizer, tokenize } from '../markdown/markdownParser.js'

const TRICKY = {
  'fences with blank lines, then a list that continues past a blank line':
    'Intro.\n\n```js\nconst a = 1\n\nconst b = 2\n```\n\nAfter code.\n\n- one\n- two\n\n  continued item\n\n- three\n\nDone.',
  'math, setext heading, table, separate block quotes and a rule':
    '# Title\n\nPara with $x$ math.\n\n$$\na^2 + b^2\n$$\n\nMore text\n===\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n> quote\n> more\n\n> second\n\n---\n\nend',
  'display math whose opener precedes blank lines':
    'Before.\n\n$$\n\nx = 1\n\n1. item\n\n$$\n\nAfter.',
  'a fence still open mid-stream, holding a fence-like line':
    'Run this:\n\n```\nunclosed fence\n\nwith ``` inline\n````\nstill code\n```\n\nafter fence',
  'tilde fence, loose list, indented continuation and an image gallery':
    '~~~py\ncode\n~~~\n\npara\n\n* a\n\n* b\n\n    deep\n\nz\n\n![one](a.png)\n\n![two](b.png)\n\nx',
  'indented code that resumes after a blank line, and an ordered list':
    'para\n\n    indented code\n\n    more code\n\npara two\n\n1. first\n2. second\n\n3. third\n\nlast',
  'a reference definition after the link it defines':
    'See [docs][ref] here.\n\nSome text.\n\n[ref]: https://example.com\n\nAfter.',
  'a definition label that spans blank lines':
    '[foo\n\nbar]: /url\n\n[foo\n\nbar]',
  'a link-first paragraph followed by code with a `]:` annotation':
    '[Docs](https://x.test) first.\n\nThen:\n\n```py\ndef f() -> list[str]:\n    pass\n```\n\ndef g() -> list[int]:\n\nend',
  'an anchor tag whose link state reaches later paragraphs':
    'Text <a href="x">\n\nhttps://example.com plain\n\nend</a> ok',
  'HTML blocks and comments that run past blank lines':
    '<div>\n\nhtml block\n\n</div>\n\n<!-- comment\n\nstill comment -->\n\nafter',
  'carriage-return line endings':
    'Windows\r\nline\r\n\r\nendings\r\n\r\nhere',
}

const MODES = [{}, { writtenByOwner: true }, { literalTags: true }, { math: false }]

function assertSameAsWholeText(appended, text, options, label) {
  const whole = tokenize(text, options)
  assert.deepEqual(appended, whole, label)
  assert.deepEqual({ ...appended.links }, { ...whole.links }, `${label}: link definitions`)
}

for (const [name, doc] of Object.entries(TRICKY)) {
  test(`appended lexing equals a whole-text lex at every frame: ${name}`, () => {
    for (const options of MODES) {
      for (const step of [1, 5]) {
        const tokenizeAppended = createAppendTokenizer()
        for (let end = 0; end <= doc.length + step; end += step) {
          const text = doc.slice(0, end)
          assertSameAsWholeText(tokenizeAppended(text, options), text, options,
            `${JSON.stringify(options)} step ${step} at ${JSON.stringify(text)}`)
        }
      }
    }
  })
}

test('finished blocks keep their token objects while the tail grows', () => {
  const tokenizeAppended = createAppendTokenizer()
  const first = tokenizeAppended('First paragraph.\n\nSecond')
  const next = tokenizeAppended('First paragraph.\n\nSecond paragraph grows')
  assert.equal(next[0], first[0], 'the closed first paragraph is reused, not re-lexed')
  assert.notEqual(next.at(-1), first.at(-1), 'the growing paragraph is lexed again')
})

test('text that is not an extension of the last text is lexed afresh', () => {
  const tokenizeAppended = createAppendTokenizer()
  tokenizeAppended('Alpha.\n\nBeta')
  const replaced = 'Gamma.\n\nDelta'
  assertSameAsWholeText(tokenizeAppended(replaced), replaced, {}, 'replacement text')
  const ownerText = 'Gamma.\nDelta <T>'
  assertSameAsWholeText(tokenizeAppended(ownerText, { writtenByOwner: true }), ownerText,
    { writtenByOwner: true }, 'a different formatter never reuses tokens')
})

test('random documents stream to the same tokens as a whole-text lex', () => {
  const pieces = ['para text', '- item', '1. num', '    indent', '```js', '```', '~~~', '$$', '$',
    'x^2', '> quote', '# head', '===', '---', '| a | b |', '|---|---|', '[ref]', '[ref]: /u',
    '<div>', '</div>', '<a href=x>', '</a>', 'http://e.test', '**bold', '`code`', '$a$',
    '![i](p.png)', '[foo', 'bar]:', '<!--', '-->', '   - nested', '<pre>', '\r\n', '\t']
  let seed = 7
  const random = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff
  for (let d = 0; d < 200; d += 1) {
    let doc = ''
    for (let i = 5 + Math.floor(random() * 30); i > 0; i -= 1) {
      doc += pieces[Math.floor(random() * pieces.length)]
        + (random() < 0.5 ? '\n' : random() < 0.5 ? '\n\n' : ' ')
    }
    const options = MODES[d % MODES.length]
    const tokenizeAppended = createAppendTokenizer()
    for (let end = 0; end <= doc.length; end += 1 + Math.floor(random() * 6)) {
      const text = doc.slice(0, end)
      assertSameAsWholeText(tokenizeAppended(text, options), text, options, JSON.stringify(text))
    }
  }
})
