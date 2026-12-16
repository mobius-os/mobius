/* A reply can become interactive only after the assistant finishes its fence. */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { click, fire, h, mount, unmountAll } from './mountedRender.js'
import { StandardMarkdown } from '../markdown/BlockRenderer.jsx'

afterEach(unmountAll)

const fence = data => ['```mobius-visual', JSON.stringify(data), '```'].join('\n')
const steps = [
  { label: 'Input', detail: 'Start here.' },
  { label: 'Output', detail: 'End here.', marks: [['score', '90%']] },
]
const flow = fence({ kind: 'flow', title: 'Steps', steps })
const reply = (text, props) => h(StandardMarkdown, { text, allowAppBlocks: true, ...props })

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
