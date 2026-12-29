import test from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement, useState } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import ArtifactPickerSection from '../ArtifactPickerSection.jsx'
import { click, fire, mount } from './mountedRender.js'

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

test('the strip follows the wheel, and rolls back to its start before the list opens', () => {
  const saved = ['ResizeObserver', 'requestAnimationFrame', 'cancelAnimationFrame']
    .map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  globalThis.ResizeObserver = class { observe() {} disconnect() {} }
  const frames = new Map()
  let nextFrame = 0
  globalThis.requestAnimationFrame = callback => { frames.set(++nextFrame, callback); return nextFrame }
  globalThis.cancelAnimationFrame = id => frames.delete(id)
  const flush = now => {
    const pending = [...frames.values()]
    frames.clear()
    act(() => pending.forEach(callback => callback(now)))
  }
  function Picker() {
    const [expanded, setExpanded] = useState(false)
    return createElement(ArtifactPickerSection, {
      artifacts: [reflection, page], expanded, onToggle: () => setExpanded(current => !current), onOpenArtifact() {},
    })
  }
  // The mounted test document dispatches no events; keep the wheel listener.
  const createNode = document.createElement
  let onWheel
  document.createElement = tag => {
    const node = createNode(tag)
    if (tag === 'ul') node.addEventListener = (type, handler) => { if (type === 'wheel') onWheel = handler }
    return node
  }
  let view
  try {
    view = mount(createElement(Picker))
    const row = view.container.querySelector('ul')
    for (const [name, value] of [['clientWidth', 200], ['scrollWidth', 500], ['scrollLeft', 0]]) {
      Object.defineProperty(row, name, { value, writable: true, configurable: true })
    }
    const wheel = deltaY => {
      let prevented = false
      onWheel({ deltaY, preventDefault() { prevented = true } })
      return prevented
    }
    assert.equal(wheel(-120), false, 'at the start, scrolling back belongs to the menu')
    assert.equal(wheel(120), true, 'a turn down moves the strip')
    for (let now = performance.now() + 60; frames.size; now += 60) flush(now)
    assert.equal(row.scrollLeft, 120)
    row.scrollLeft = 300
    assert.equal(wheel(120), false, 'at the end, the menu scrolls again')

    const toggle = () => view.container.querySelector('[aria-expanded]')
    click(toggle())
    assert.equal(toggle().getAttribute('aria-expanded'), 'false', 'still a strip while it rolls back')
    flush(performance.now() + 100)
    assert.ok(row.scrollLeft > 0 && row.scrollLeft < 300)
    flush(performance.now() + 1000)
    assert.equal(row.scrollLeft, 0)
    assert.equal(toggle().getAttribute('aria-expanded'), 'true')
  } finally {
    view?.unmount()
    document.createElement = createNode
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  }
})

test('a mouse drag on the strip never opens the icon it ends on; a plain click still does', () => {
  const previousObserver = globalThis.ResizeObserver
  globalThis.ResizeObserver = class { observe() {} disconnect() {} }
  const view = mount(createElement(ArtifactPickerSection, { artifacts: [reflection, page], expanded: false }))
  try {
    const row = view.container.querySelector('ul')
    const target = row.querySelector('button')
    Object.assign(row, { clientWidth: 200, scrollWidth: 500, setPointerCapture() {} })
    // Whether the row stops the click that follows a press moved by (dx, dy).
    const swallowsClickAfter = (dx, dy) => {
      const pointer = { target, pointerType: 'mouse', pointerId: 1, button: 0 }
      fire(row, 'onPointerDown', { ...pointer, buttons: 1, clientX: 100, clientY: 0 })
      fire(row, 'onPointerMove', { ...pointer, buttons: 1, clientX: 100 + dx, clientY: dy })
      const scrolled = row.scrollLeft
      // Hold still before release so no glide is left running.
      const now = performance.now
      performance.now = () => now.call(performance) + 100
      try {
        fire(row, 'onPointerUp', { ...pointer, type: 'pointerup', buttons: 0, clientX: 100 + dx, clientY: dy })
      } finally { performance.now = now }
      let stopped = false
      fire(row, 'onClickCapture', { target, detail: 1, preventDefault() {}, stopPropagation() { stopped = true } })
      return { scrolled, stopped }
    }
    row.scrollLeft = 0
    assert.deepEqual(swallowsClickAfter(0, 0), { scrolled: 0, stopped: false }, 'a plain click opens')
    assert.deepEqual(swallowsClickAfter(-40, 0), { scrolled: 40, stopped: true }, 'a sideways drag scrolls')
    row.scrollLeft = 0
    assert.deepEqual(swallowsClickAfter(40, 0), { scrolled: 0, stopped: true }, 'nothing to scroll at the start')
    assert.deepEqual(swallowsClickAfter(0, 40), { scrolled: 0, stopped: true }, 'a drag down')
    assert.deepEqual(swallowsClickAfter(0, 0), { scrolled: 0, stopped: false }, 'the next click opens again')
  } finally {
    view.unmount()
    globalThis.ResizeObserver = previousObserver
  }
})
