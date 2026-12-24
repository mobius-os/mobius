import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import ModelOption from '../ModelOption.jsx'

const Logo = () => createElement('svg', { 'aria-hidden': 'true' })
const EFFORTS = [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }]
const render = props => renderToStaticMarkup(createElement(ModelOption, { Logo, label: 'Model A', onSelect() {}, ...props }))

test('only the selected model shows its effort stepper', () => {
  assert.match(render({ selected: true, efforts: EFFORTS, effort: 'high' }), /class="model-option__effort"[^]*role="radiogroup"/)
  assert.doesNotMatch(render({ selected: false, efforts: EFFORTS }), /model-option__effort/)
})

test('a selected model without an effort scale leaves no empty gap under its row', () => {
  assert.doesNotMatch(render({ selected: true, efforts: [] }), /model-option__effort/)
})

test('a model id subtitle reads in the mono face; words stay in the text face', () => {
  assert.match(render({ subtitle: 'claude-opus-5-5', subtitleIsId: true }), /class="model-option__sub model-option__sub--id">claude-opus-5-5</)
  assert.match(render({ subtitle: 'Claude Code' }), /class="model-option__sub">Claude Code</)
  assert.doesNotMatch(render({}), /model-option__sub/)
})

test('a surface follow-up renders under the row, in the stepper’s place', () => {
  const html = render({ selected: true, efforts: [], children: createElement('p', { className: 'confirm' }, 'Switch?') })
  assert.match(html, /<\/div><p class="confirm">Switch\?<\/p><\/div>$/)
})

test('without a separate setup the whole row, logo included, is the one selection button', () => {
  const html = render({})
  assert.equal(html.match(/<button/g).length, 1)
  assert.match(html, /<button type="button" class="model-option__button model-option__button--whole" aria-pressed="false"><span class="model-option__icon">/)
  // With setup, the logo is its own button and never selects the model.
  const withSetup = render({ setup: { label: 'Set up Provider', open() {} } })
  assert.match(withSetup, /<button type="button" class="model-option__icon-button" aria-label="Set up Provider"[^>]*><span class="model-option__icon">[^]*<\/button><button type="button" class="model-option__button" aria-pressed="false"><span class="model-option__main">/)
})
