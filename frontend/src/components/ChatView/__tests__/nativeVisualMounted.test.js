/* A reply can become interactive only after the assistant finishes its fence. */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import DOMPurify from 'dompurify'
import { click, fire, h, mount, unmountAll } from './mountedRender.js'
import { StandardMarkdown } from '../markdown/BlockRenderer.jsx'
import { plainTextFromFragment } from '../markdownClipboard.js'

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
