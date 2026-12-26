/** Rendering is a reversible presentation of exact Markdown, not a rewrite of the draft. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EditorState } from '@codemirror/state'
import { composerMarkdownDecorations, composerMarkdownLanguage } from '../composerMarkdown.js'
function presentation(text, caret = text.length, options = {}) {
  const state = EditorState.create({ doc: text, selection: { anchor: caret }, extensions: [composerMarkdownLanguage] })
  const spans = []
  composerMarkdownDecorations(state, options).between(0, text.length, (from, to, value) => spans.push({ from, to, ...value.spec }))
  assert.equal(state.doc.toString(), text)
  return spans
}
function hidden(spans) { return spans.filter(span => span.from < span.to && !span.class && !span.widget) }
test('completed bold, emphasis, code and links render without markers away from the caret', () => {
  const text = '**bold** _italic_ `code` [label](https://example.com)\nnext'
  const spans = presentation(text)
  for (const style of ['cm-md-strong', 'cm-md-emphasis', 'cm-md-code', 'cm-md-link']) assert.ok(spans.some(span => span.class === style), style)
  assert.ok(hidden(spans).some(span => text.slice(span.from, span.to) === 'https://example.com'))
  assert.ok(hidden(spans).some(span => text.slice(span.from, span.to) === '**'))
})
test('editing a construct reveals its source without losing formatted text', () => {
  const spans = presentation('**bold** elsewhere', 4)
  assert.equal(hidden(spans).length, 0)
  assert.ok(spans.some(span => span.class === 'cm-md-strong'))
  assert.equal(spans.filter(span => span.class === 'cm-md-syntax').length, 2)
})
test('incomplete Markdown stays editable source', () => {
  assert.equal(hidden(presentation('**unfinished')).length, 0)
})
test('a just-closed inline construct renders while the caret rests on its boundary', () => {
  assert.equal(hidden(presentation('**bold**')).length, 2)
  assert.equal(hidden(presentation('**bold** more', 0)).length, 2)
  const link = '[label](https://example.com)'
  assert.ok(hidden(presentation(link)).some(span => link.slice(span.from, span.to) === 'https://example.com'))
})
function selected(text, anchor, head) {
  const state = EditorState.create({ doc: text, selection: { anchor, head }, extensions: [composerMarkdownLanguage] })
  const spans = []
  composerMarkdownDecorations(state).between(0, text.length, (from, to, value) => spans.push({ from, to, ...value.spec }))
  return spans
}
test('a selection reveals constructs it crosses but not ones it only touches', () => {
  assert.equal(hidden(selected('**bold** more', 8, 13)).length, 2)
  assert.equal(hidden(selected('**bold** more', 5, 10)).length, 0)
})
test('composition reveals only the construct under the composed word, never the whole draft', () => {
  // Mobile keyboards compose nearly every word; formatting elsewhere must stay rendered.
  const text = '**bold** and _soft_ wor'
  assert.equal(hidden(presentation(text, text.length, { composing: true })).length, 4)
  // An IME may claim the whole token touching the caret, so keep that source intact.
  assert.equal(hidden(presentation('**bold**', 8, { composing: true })).length, 0)
  assert.equal(hidden(presentation('**bold**\nnext', 13, { composing: true })).length, 2)
})
test('block markers stay visible while the caret is on their line', () => {
  // A lone `#` is already an empty heading; hiding it would erase what was just typed.
  assert.equal(hidden(presentation('#')).length, 0)
  assert.equal(hidden(presentation('# Heading')).length, 0)
  // Likewise a just-typed `-` may still become `-5`.
  assert.equal(presentation('-').filter(span => span.widget).length, 0)
  assert.equal(presentation('1.').filter(span => span.widget).length, 0)
})
const markers = spans => spans.filter(span => span.widget).map(span => span.widget.label)
test('a list item keeps its rendered marker while it is being typed', () => {
  // A typed `- ` becomes a bullet at once, as in familiar editors, and stays
  // one while the item is edited: replacing it shows rather than erases it.
  assert.deepEqual(markers(presentation('- ')), ['•'])
  assert.deepEqual(markers(presentation('- item')), ['•'])
  assert.deepEqual(markers(presentation('1. one\n2. two')), ['1.', '2.'])
  // The caret or a selection inside the marker itself reveals its source.
  assert.deepEqual(markers(presentation('- item', 1)), [])
  assert.deepEqual(markers(selected('- item', 0, 4)), [])
})
test('list items hang their wrapped lines and nest by depth', () => {
  const text = '- top\n  - nested\n    - deeper\n\n9. nine\n10. ten\nafter'
  const spans = presentation(text)
  assert.deepEqual(markers(spans), ['•', '◦', '▪', '9.', '10.'])
  // Indentation, marker and space are one widget: the line's indent comes from depth.
  const nested = spans.find(span => span.widget?.label === '◦')
  assert.equal(text.slice(nested.from, nested.to), '  - ')
  const lines = spans.filter(span => span.class === 'cm-md-list-line')
  assert.deepEqual(lines.map(span => span.attributes.style.match(/depth: (\d+)/)[1]), ['0', '1', '2', '0', '0'])
  // An ordered list's markers share the widest marker's width so its text aligns.
  const widths = lines.slice(3).map(span => span.attributes.style.match(/marker: ([\d.]+em)/)[1])
  assert.equal(widths[0], widths[1])
})
test('escaped characters show as the sent message will', () => {
  const text = '\\- not a list \\*literal\\*'
  const spans = presentation(text, text.length, { focused: false })
  assert.deepEqual(hidden(spans).map(span => text.slice(span.from, span.to)), ['\\', '\\', '\\'])
  assert.deepEqual(hidden(presentation(text, 15)).map(span => span.from), [0, 23], 'the escape being edited shows')
})
test('images never create fetchable widgets and raw HTML is just text', () => {
  assert.equal(presentation('![alt](https://example.com/private.png) <img src="https://example.com">\nnext').length, 0)
})
test('headings, lists and fenced code render without hiding line breaks', () => {
  const text = '# Heading\n- **item**\n```js\nlet a = 1\n```\nnext'
  const spans = presentation(text)
  assert.ok(spans.some(span => span.class?.includes('cm-md-heading')))
  assert.ok(spans.some(span => span.widget))
  assert.ok(spans.some(span => span.class?.startsWith('cm-md-code-line')))
  assert.ok(hidden(spans).every(span => !text.slice(span.from, span.to).includes('\n')))
})
test('headings align with prose, with the original Markdown visible when editing', () => {
  const text = '###   Heading\nnext'
  assert.deepEqual(hidden(presentation(text)).map(span => text.slice(span.from, span.to)), ['###   '])
  assert.equal(hidden(presentation(text, text.indexOf('Heading'))).length, 0)
})
test('bare URLs preview as links, but never a prefix of an address pointing elsewhere or text inside code', () => {
  const links = ['https://example.com/owner/repo', 'https://docs.example.com/guide?page=2']
  const notLinks = [
    'https://example.com@other.example/path',
    'https://example.com\\@other.example/path',
    '`https://example.com/owner/repo`',
  ]
  const text = [...links, ...notLinks].join('\n')
  const linked = presentation(text).filter(span => span.class === 'cm-md-link')
  assert.deepEqual(linked.map(span => text.slice(span.from, span.to)), links)
  assert.equal(presentation(text).filter(span => span.widget).length, 0)
})
test('code content forms one rounded block without hiding fence rows from the caret', () => {
  const text = '```js\nfirst\n\nlast\n```\nnext'
  const codeLines = (spans) => spans.filter(span => span.class?.startsWith('cm-md-code'))
    .map(span => [text.slice(span.from).split('\n')[0], span.class])
  assert.deepEqual(codeLines(presentation(text)), [
    ['```js', 'cm-md-code-fence'],
    ['first', 'cm-md-code-line cm-md-code-start'],
    ['', 'cm-md-code-line'],
    ['last', 'cm-md-code-line cm-md-code-end'],
    ['```', 'cm-md-code-fence'],
  ])
  assert.deepEqual(codeLines(presentation(text, text.indexOf('first'))).filter(([, style]) => /-start|-end/.test(style)), [
    ['```js', 'cm-md-code-line cm-md-code-start'],
    ['```', 'cm-md-code-line cm-md-code-end'],
  ])
  assert.equal(hidden(presentation(text, text.indexOf('first'))).length, 0)
})
test('blur renders even the construct containing the saved caret', () => {
  assert.equal(hidden(presentation('**bold**', 4, { focused: false })).length, 2)
})
test('the composer language presents drafts exactly like full Markdown support without its HTML grammars', async () => {
  const { markdown, markdownLanguage } = await import('@codemirror/lang-markdown')
  const drafts = [
    '# Title\n**bold** _it_ ~~gone~~ `code` [a](https://x.test "t") https://bare.test',
    '- [ ] task\n- item\n> quote\n\n```js\nconst a = 1\n```\n<div>raw <b>html</b></div>\n![img](https://x.test/i.png)',
  ]
  const spans = (text, extension) => [0, text.length].map(caret => {
    const state = EditorState.create({ doc: text, selection: { anchor: caret }, extensions: [extension] })
    const out = []
    composerMarkdownDecorations(state).between(0, text.length, (from, to, value) => out.push([from, to, value.spec.class ?? null, !!value.spec.widget]))
    return out
  })
  for (const draft of drafts) {
    assert.deepEqual(spans(draft, composerMarkdownLanguage), spans(draft, markdown({ base: markdownLanguage, addKeymap: false })))
  }
})
test('ordered list labels stay readable to screen readers; bullets are decoration', () => {
  const previous = globalThis.document
  globalThis.document = { createElement: () => ({ attributes: {}, setAttribute(name, value) { this.attributes[name] = value } }) }
  try {
    const widgets = presentation('1. one\n- two\nnext', 17).filter(span => span.widget).map(span => span.widget.toDOM())
    assert.deepEqual(widgets.map(node => [node.textContent, node.attributes['aria-hidden']]), [['1.', undefined], ['•', 'true']])
  } finally {
    globalThis.document = previous
  }
})

test('a line followed by a lone dash or equals stays plain text while a list is being started', () => {
  for (const text of ['Things to check:\n-', 'Title\n===']) {
    const spans = presentation(text)
    assert.ok(!spans.some(span => /cm-md-heading/.test(span.class ?? '')), text)
    assert.ok(!hidden(spans).length, text)
  }
  assert.ok(presentation('# Title\nbody').some(span => /cm-md-heading-1/.test(span.class ?? '')))
})
test('a link whose text is a web address keeps that text and hides only its target', () => {
  const address = 'https://example.com/pull/2'
  for (const [text, label] of [[`one[${address}](${address})`, address], [`[see ${address}](https://other.example)`, `see ${address}`]]) {
    const gone = hidden(presentation(text)).sort((a, b) => a.from - b.from)
    const shown = [...text].filter((_, i) => !gone.some(span => span.from <= i && i < span.to)).join('')
    assert.equal(shown, text.startsWith('one') ? `one${label}` : label)
  }
})
