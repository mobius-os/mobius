import test from 'node:test'
import assert from 'node:assert/strict'
import { createElement, useState } from 'react'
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

test('one artifact still opens directly from its full-width row', () => {
  const opened = []
  const view = mount(createElement(ArtifactPickerSection, {
    artifacts: [reflection],
    onOpenArtifact: artifact => opened.push(artifact.key),
  }))
  try {
    assert.equal(view.container.querySelector('h2'), null)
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

test('Show all reveals a named list even when the icons already fit', () => {
  const previousObserver = globalThis.ResizeObserver
  globalThis.ResizeObserver = class {
    observe(row) {
      Object.assign(row, { clientWidth: 300, scrollWidth: 300, scrollLeft: 0 })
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
    assert.equal(toggle().getAttribute('aria-label'), 'Show all artifacts')
    assert.equal(toggle().getAttribute('aria-controls'), row.id)
    const artwork = [...row.querySelectorAll('.icon-strip__icon')].map(icon => icon.outerHTML)
    const firstButton = row.querySelector('button')
    const firstIcon = row.querySelector('.icon-strip__icon')
    click(toggle())
    assert.equal(toggle().getAttribute('aria-expanded'), 'true')
    assert.match(toggle().textContent, /Show less/)
    assert.equal(toggle().getAttribute('aria-label'), null, 'the visible "Show less" is the name')
    assert.ok(row.matches('.composer-popover__artifact-list'))
    const names = [...row.querySelectorAll('.composer-popover__row-title')]
    assert.deepEqual(names.map(node => node.textContent), ['Reflection', 'Launch plan'])
    assert.deepEqual([...row.querySelectorAll('.icon-strip__icon')].map(icon => icon.outerHTML), artwork)
    assert.equal(row.querySelector('button'), firstButton, 'first artifact button stays mounted')
    assert.equal(row.querySelector('.icon-strip__icon'), firstIcon, 'first artwork stays mounted')
    assert.deepEqual(opened, [])

    click(names[1].closest('button'))
    assert.deepEqual(opened, ['artifact:plan'])
    assert.equal(toggle().getAttribute('aria-expanded'), 'true')

    click(toggle())
    assert.ok(row.matches('.icon-strip__grid--row'))
    assert.equal(toggle().getAttribute('aria-expanded'), 'false')
    assert.equal(row.querySelector('.icon-strip__icon'), firstIcon)
    click(container.querySelector('[aria-label="Reflection, app"]'))
    assert.deepEqual(opened, ['artifact:plan', 'app:8'])
  } finally {
    view?.unmount()
    globalThis.ResizeObserver = previousObserver
  }
})
