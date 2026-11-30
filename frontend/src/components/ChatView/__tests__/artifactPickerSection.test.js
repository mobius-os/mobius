import test from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement, useState } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import ArtifactPickerSection from '../ArtifactPickerSection.jsx'
import { click, mount } from './mountedRender.js'

const reflection = {
  key: 'app:8',
  kind: 'app',
  title: 'Reflection',
  touchedAt: '2026-08-27T17:00:00Z',
  app: { id: 8, name: 'Reflection', icon_url: '/api/apps/8/icon?v=1' },
}
const page = {
  key: 'artifact:plan',
  kind: 'artifact',
  title: 'Launch plan',
  version: 3,
}

test('one artifact preserves its count and opens directly', () => {
  const opened = []
  const view = mount(createElement(ArtifactPickerSection, {
    artifacts: [reflection],
    onOpenArtifact: artifact => opened.push(artifact.key),
  }))
  try {
    assert.match(view.container.textContent, /Latest artifacts1/)
    assert.ok(view.container.querySelector('[aria-label="1 total artifact"]'))
    assert.equal(view.container.querySelector('[aria-expanded]'), null)
    const row = view.container.querySelector('button')
    assert.match(row.textContent, /Reflection/)
    click(row)
    assert.deepEqual(opened, ['app:8'])
  } finally {
    view.unmount()
  }
})

test('the horizontal strip contains apps and documents in their original order', () => {
  const html = renderToStaticMarkup(createElement(ArtifactPickerSection, {
    artifacts: [{ ...reflection, unseen: true }, page],
    expanded: false,
  }))

  assert.match(html, /<h2[^>]*>.*Artifacts <span[^>]*>2<\/span><\/h2>/)
  assert.match(html, /icon-strip__grid--row/)
  assert.match(html, /aria-label="Reflection, new app update".*src="\/api\/apps\/8\/icon\?v=1&amp;size=128".*aria-label="Launch plan, document, version 3"/)
  assert.match(html, /composer-popover__artifact-tile-dot/)
  assert.match(html, /composer-popover__document-tile/)
})

test('Show all wraps overflowing tiles without opening one; each tile opens its own artifact', () => {
  const previousObserver = globalThis.ResizeObserver
  let resize
  let observed
  let width = 60
  globalThis.ResizeObserver = class {
    constructor(callback) { resize = callback }
    observe(row) {
      observed = row
      Object.assign(row, { clientWidth: width, scrollWidth: 114, scrollLeft: 0 })
      resize()
    }
    disconnect() {}
  }
  const opened = []
  function Picker() {
    const [expanded, setExpanded] = useState(false)
    return createElement(ArtifactPickerSection, {
      artifacts: [reflection, page],
      expanded,
      onToggle: () => setExpanded(current => !current),
      onOpenArtifact: artifact => opened.push(artifact.key),
    })
  }
  let view
  try {
    view = mount(createElement(Picker))
    const { container } = view
    const row = container.querySelector('ul')
    const toggle = () => container.querySelector('[aria-expanded]')
    assert.match(toggle().textContent, /Show all/)
    assert.equal(toggle().getAttribute('aria-controls'), row.id)
    click(toggle())
    assert.equal(toggle().getAttribute('aria-expanded'), 'true')
    assert.match(toggle().textContent, /Show less/)
    assert.ok(row.matches('.icon-strip__grid--expanded'))
    assert.deepEqual(opened, [])

    click(container.querySelector('[aria-label="Launch plan, document, version 3"]'))
    assert.deepEqual(opened, ['artifact:plan'])
    assert.equal(toggle().getAttribute('aria-expanded'), 'true')

    click(toggle())
    assert.ok(row.matches('.icon-strip__grid--row'))
    act(() => { width = 300; observed.clientWidth = width; resize() })
    assert.equal(toggle(), null, 'Show all is not needed when all the tiles fit')
    click(container.querySelector('[aria-label="Reflection, app"]'))
    assert.deepEqual(opened, ['artifact:plan', 'app:8'])
  } finally {
    view?.unmount()
    globalThis.ResizeObserver = previousObserver
  }
})
