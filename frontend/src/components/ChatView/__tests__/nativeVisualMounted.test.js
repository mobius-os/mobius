/* A reply can become interactive only after the assistant finishes its fence. */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import DOMPurify from 'dompurify'
import { click, fire, h, mount, unmountAll } from './mountedRender.js'
import { StandardMarkdown } from '../markdown/BlockRenderer.jsx'
import { copyMarkdownSelection, plainTextFromFragment } from '../markdownClipboard.js'
import { stretchClipboard } from '../messageCopy.js'
import { markdownHtml } from '../markdown/markdownParser.js'

afterEach(unmountAll)
// The fake DOM cannot host DOMPurify; code shown once the highlighter has
// loaded passes through unchanged (codeHighlightCache.test.js does the same).
DOMPurify.sanitize ??= html => html

const fence = data => ['```mobius-visual', JSON.stringify(data), '```'].join('\n')
const steps = [
  { label: 'Input', detail: 'Start here.' },
  { label: 'Output', detail: 'End here.', marks: [['score', '90%']] },
]
const flow = fence({ kind: 'flow', title: 'Steps', steps })
const reply = (text, props) => h(StandardMarkdown, { text, allowAppBlocks: true, ...props })
const loadVisuals = () => act(async () => { await import('../markdown/NativeVisual.jsx') })

// First in this file: the renderer module has not loaded yet.
test('a visual keeps its code readable until its renderer loads, and invalid data never waits', async () => {
  const invalid = mount(reply(fence({ kind: 'flow', title: 'Broken', steps: [] })))
  const view = mount(reply(flow))
  for (const { container } of [invalid, view]) {
    assert.ok(container.querySelector('pre'), 'the code shows while the renderer is pending')
    assert.doesNotMatch(container.textContent, /Loading/)
  }
  await loadVisuals()
  assert.ok(invalid.container.querySelector('pre'), 'invalid data stays code')
  assert.ok(!view.container.querySelector('pre'), 'valid data becomes the visual')
})

test('the reply stays code while it is still running, even when this text is not its tail', async () => {
  const view = mount(reply(flow, { replyStreaming: true }))
  await loadVisuals()
  assert.ok(view.container.querySelector('pre'))
  view.rerender(reply(flow))
  assert.ok(!view.container.querySelector('pre'), 'the settled reply shows the visual')
})

test('copying a reply reads each visual as its data, not its controls', async () => {
  const chart = mount(reply(fence({
    kind: 'loss-curve', title: 'Loss', caption: 'Two epochs.', samples: [[2, 1.5], [1, 1.2]],
  })))
  const diagram = mount(reply(flow))
  await loadVisuals()
  assert.equal(plainTextFromFragment(chart.container),
    'Loss\n\nTwo epochs.\n\nEpoch\tTraining\tValidation\n1\t2\t1.5\n2\t1\t1.2')
  assert.equal(plainTextFromFragment(diagram.container),
    'Steps\n\n1. Input: Start here.\n2. Output: End here. (score 90%)')
})

test('only a closed, valid visual in a settled assistant reply replaces its code', async () => {
  const view = mount(reply(flow, { isStreaming: true }))
  const isCode = () => assert.ok(view.container.querySelector('pre'))
  isCode()
  for (const props of [{ writtenByOwner: true }, { allowAppBlocks: false }]) {
    view.rerender(reply(flow, props))
    isCode()
  }
  for (const text of [flow.slice(0, -3), flow.replace('mobius-visual', 'json'), flow.replace(/^/gm, '> ')]) {
    view.rerender(reply(text))
    isCode()
  }
  await act(async () => {
    view.rerender(reply(flow))
    await import('../markdown/NativeVisual.jsx')
  })
  assert.equal(view.container.querySelector('pre'), null)
  const buttons = view.container.querySelectorAll('button')
  assert.equal(buttons[0].getAttribute('aria-pressed'), 'true')
  click(buttons[1])
  assert.equal(buttons[1].getAttribute('aria-pressed'), 'true')
  assert.match(view.container.textContent, /90%.*End here/)
  view.rerender(reply(flow.replace('Steps', 'Another diagram')))
  assert.match(view.container.textContent, /Start here/)
  view.rerender(reply(fence({ kind: 'flow', title: 'Broken', steps: [] })))
  isCode()
})

test('changing the epoch updates both values and the validation note', async () => {
  const text = fence({ kind: 'loss-curve', title: 'Loss', samples: [[2, 1], [1, 2]] })
  const view = mount(reply(text, { isStreaming: true }))
  await act(async () => {
    view.rerender(reply(text))
    await import('../markdown/NativeVisual.jsx')
  })
  const slider = view.container.querySelector('input')
  assert.equal(slider.getAttribute('aria-valuetext'), 'Epoch 2: training 1, validation 2')
  fire(slider, 'onChange', { target: { value: '1' } })
  assert.equal(slider.getAttribute('aria-valuetext'), 'Epoch 1: training 2, validation 1')
  assert.match(view.container.textContent, /Lowest validation/)
})

// Selection over the fake DOM by character position across its text nodes:
// just what Copy's selection handler reads (markdownClipboard.js).
const textNodes = node => node.nodeType === 3 ? [node] : node.childNodes.flatMap(textNodes)
const Element = Object.getPrototypeOf(document.body)
Element.cloneNode ??= function cloneNode() {
  const copy = document.createElement(this.tagName.toLowerCase())
  for (const [name, value] of this.attributes) copy.setAttribute(name, value)
  return copy
}
// Inserting a fragment inserts its children, as in a browser.
const insertBefore = Element.insertBefore
Element.insertBefore = function insertFragment(child, before) {
  if (child.nodeType !== 11) return insertBefore.call(this, child, before)
  for (const part of [...child.childNodes]) insertBefore.call(this, part, before)
  return child
}
class FakeRange {
  constructor(start = 0, end = 0) { Object.assign(this, { start, end }) }
  span(node) {
    let at = 0
    for (const text of textNodes(document)) {
      if (text === node) return [at, at + text.nodeValue.length]
      at += text.nodeValue.length
    }
  }
  spanOf(node) {
    const texts = textNodes(node)
    return [this.span(texts[0])[0], this.span(texts.at(-1))[1]]
  }
  selectNodeContents(node) { [this.start, this.end] = this.spanOf(node) }
  setStart(text, offset) { this.start = this.span(text)[0] + offset }
  setEnd(text, offset) { this.end = this.span(text)[0] + offset }
  cloneRange() { return new FakeRange(this.start, this.end) }
  get collapsed() { return this.start >= this.end }
  toString() { return textNodes(document).map(text => text.nodeValue).join('').slice(this.start, this.end) }
  boundary(position, atEnd) {
    return textNodes(document).find(text => {
      const [from, to] = this.span(text)
      return atEnd ? from < position && position <= to : from <= position && position < to
    })
  }
  get startContainer() { return this.boundary(this.start, false) }
  get endContainer() { return this.boundary(this.end, true) }
  get startOffset() { return this.start - this.span(this.startContainer)[0] }
  get endOffset() { return this.end - this.span(this.endContainer)[0] }
  get commonAncestorContainer() {
    let node = this.startContainer
    while (!(node === this.endContainer || node.contains?.(this.endContainer))) node = node.parentNode
    return node
  }
  intersectsNode(node) {
    const texts = textNodes(node)
    if (!texts.length) return false
    const [from, to] = this.spanOf(node)
    return from < this.end && this.start < to
  }
  clonePart(node) {
    if (!this.intersectsNode(node)) return null
    if (node.nodeType === 3) {
      const [from] = this.span(node)
      return document.createTextNode(node.nodeValue.slice(Math.max(0, this.start - from), this.end - from))
    }
    const copy = node.cloneNode(false)
    for (const child of node.childNodes) {
      const part = this.clonePart(child)
      if (part) copy.appendChild(part)
    }
    return copy
  }
  cloneContents() {
    const fragment = document.createElement('div')
    fragment.nodeType = 11
    const ancestor = this.commonAncestorContainer
    for (const child of ancestor.nodeType === 3 ? [ancestor] : ancestor.childNodes) {
      const part = this.clonePart(child)
      if (part) fragment.appendChild(part)
    }
    return fragment
  }
}
document.createRange = () => new FakeRange()

function copySelection(container, [from, fromOffset], [to, toOffset]) {
  const textAt = (text) => textNodes(container).find(node => node.nodeValue === text)
  const range = new FakeRange()
  range.setStart(textAt(from), fromOffset)
  range.setEnd(textAt(to), toOffset)
  document.getSelection = () => ({ rangeCount: 1, isCollapsed: range.collapsed, getRangeAt: () => range })
  const written = {}
  const copied = copyMarkdownSelection({
    currentTarget: container,
    clipboardData: { setData: (type, value) => { written[type] = value } },
    preventDefault() {},
  }, () => '')
  assert.ok(copied)
  return written
}

test('a selection copies the visual as its data only when it covers the whole visual', async () => {
  const text = `Intro words.\n\n${flow}\n\nOutro words.`
  const view = mount(h('div', { 'data-markdown-block': 0 }, reply(text)))
  await loadVisuals()
  const visual = 'Steps\n\n1. Input: Start here.\n2. Output: End here. (score 90%)'

  const inTitle = copySelection(view.container, ['Steps', 1], ['Steps', 4])
  assert.equal(inTitle['text/plain'], 'tep', 'part of the title is just that text')
  assert.doesNotMatch(inTitle['text/markdown'], /Start here/)

  const intoTitle = copySelection(view.container, ['Intro words.', 6], ['Steps', 3])
  assert.equal(intoTitle['text/plain'], 'words.\n\nSte', 'a selection ending inside the visual')
  assert.doesNotMatch(intoTitle['text/markdown'], /Start here/)

  const fromDetail = copySelection(view.container, ['Start here.', 6], ['Outro words.', 5])
  assert.equal(fromDetail['text/plain'], 'here.\n\nOutro', 'a selection starting inside the visual')

  const across = copySelection(view.container, ['Intro words.', 6], ['Outro words.', 5])
  assert.equal(across['text/plain'], `words.\n\n${visual}\n\nOutro`, 'a whole visual reads as its data')
  assert.match(across['text/markdown'], /Start here\.\n2\\. Output: End here\./)
})

test('a part of one visual never copies as the data of another visual it reads like', async () => {
  // Cut after "Draft ", the first flow shows exactly the text of the second.
  const draft = fence({ kind: 'flow', title: 'Draft Steps', steps: [steps[0], { label: 'Output', detail: 'Draft end.' }] })
  const view = mount(h('div', { 'data-markdown-block': 0 }, reply(`${draft}\n\n${flow}\n\nOutro words.`)))
  await loadVisuals()
  const visual = 'Steps\n\n1. Input: Start here.\n2. Output: End here. (score 90%)'

  const copied = copySelection(view.container, ['Draft Steps', 6], ['Outro words.', 5])
  for (const type of ['text/plain', 'text/markdown']) {
    assert.doesNotMatch(copied[type], /Draft/, `${type}: nothing before the selection`)
  }
  const plain = copied['text/plain']
  assert.ok(plain.startsWith('Steps\n') && plain.endsWith(`\n\n${visual}\n\nOutro`), 'the whole second flow reads as its data')
  assert.equal(plain.split('End here.').length, 2, 'the cut first flow copies its selected text, not data')
})

test('whole-reply Copy reads a visual the same whether or not its row is on screen', async () => {
  const chart = fence({ kind: 'loss-curve', title: 'Loss', caption: 'Two epochs.', samples: [[2, 1.5], [1, 1.2]] })
  for (const markdown of [chart, flow]) {
    const view = mount(h('li', { className: 'chat__msg', 'data-key': 'row-1' },
      h('div', { 'data-markdown-block': 0 }, reply(markdown))))
    await loadVisuals()
    const part = { key: 'row-1', block: 0, markdown }
    const onScreen = stretchClipboard([part], view.container)
    assert.match(onScreen.plainText, /^(Loss|Steps)\n\n/, 'the mounted row reads its data')
    assert.deepEqual(stretchClipboard([part], null), onScreen, 'the fetched start reads the same')
  }
})

test('Copy of a reply that is not on screen keeps prose and every other fence as it renders', () => {
  // The fake DOM cannot parse HTML: the template reads back what it was given,
  // without its tags, so the test sees exactly which HTML Copy rendered.
  const createElement = document.createElement
  document.createElement = tag => tag !== 'template' ? createElement(tag) : {
    set innerHTML(html) { this.content = document.createTextNode(html.replace(/<[^>]+>/g, '')) },
  }
  const plain = markdown => stretchClipboard([{ key: 'gone', block: 0, markdown }], null).plainText
  const asHtml = markdown => markdownHtml(markdown).replace(/<[^>]+>/g, '').trim()
  try {
    assert.equal(plain(`Intro.\n\n${flow}\n\nOutro.`),
      'Intro.\n\nSteps\n\n1. Input: Start here.\n2. Output: End here. (score 90%)\n\nOutro.')
    const broken = fence({ kind: 'flow', title: 'Broken', steps: [] })
    for (const markdown of [broken, flow.slice(0, -3), flow.replace(/^/gm, '> '), `- item\n\n  ${flow.replace(/\n/g, '\n  ')}`]) {
      assert.equal(plain(markdown), asHtml(markdown), 'invalid, open and nested fences stay code')
    }
  } finally {
    document.createElement = createElement
  }
})
