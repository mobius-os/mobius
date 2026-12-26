import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement as h } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { Button, IconButton, AppHeader, Section, ListRow } = await vite.ssrLoadModule('/src/appkit/index.js')
const { KIT_CSS } = await vite.ssrLoadModule('/src/appkit/styles.js')

test('a disabled or loading link has no address and no click handler (Review Bot, #2932)', () => {
  const onClick = () => {}
  for (const state of [{ disabled: true }, { loading: true }]) {
    const link = Button.render({ href: '/x', onClick, children: 'Open', ...state }, null)
    assert.equal(link.type, 'a')
    assert.equal(link.props.href, undefined)
    assert.equal(link.props.onClick, undefined)
    assert.equal(link.props['aria-disabled'], 'true')
    assert.equal(link.props.role, 'link')
  }
  const link = Button.render({ href: '/x', onClick, children: 'Open' }, null)
  assert.equal(link.props.href, '/x')
  assert.equal(link.props.onClick, onClick)
})

test('a disabled link row has no address and no click handler', () => {
  const row = props => ListRow.render({ title: 'Row', href: '/x', onClick() {}, ...props }, null).props.children[0]
  assert.equal(row({}).props.href, '/x')
  const off = row({ disabled: true })
  assert.equal(off.type, 'a')
  assert.equal(off.props.href, undefined)
  assert.equal(off.props.onClick, undefined)
  assert.equal(off.props['aria-disabled'], 'true')
  assert.equal(off.props['data-interactive'], undefined)
})

test('a section shows its description without a title', () => {
  assert.match(renderToStaticMarkup(h(Section, { description: 'Only this' })), /Only this/)
})

test('a section keeps its actions together, beside a text block that gives way', () => {
  const html = renderToStaticMarkup(h(Section, { title: 'Lists', actions: [h('i', { key: 1 }), h('b', { key: 2 })] }))
  assert.match(html, /<div class="m-section__titles">.*<\/div><div class="m-section__actions"><i><\/i><b><\/b><\/div>/)
  assert.match(KIT_CSS, /\.m-section__actions \{[^}]*flex: none/)
  assert.doesNotMatch(renderToStaticMarkup(h(Section, { title: 'Lists' })), /m-section__actions/)
})

test('the back link sits in the header\'s lead, so its tap area does not stretch', () => {
  const html = renderToStaticMarkup(h(AppHeader, { back: { label: 'Tasks', onClick() {} } }))
  assert.match(html, /<div class="m-app-header__lead"><button type="button" class="m-back" aria-label="Back to Tasks">/)
})

test('an icon button keeps its name', () => {
  assert.match(renderToStaticMarkup(h(IconButton, { label: 'Delete', color: 'danger' })), /aria-label="Delete"/)
})

// Order decides between button rules only while each weighs one class.
test('button variant, size, tone and state rules sit in :where()', () => {
  assert.deepEqual(KIT_CSS.match(/^\s*\.m-btn\[data-[^\]]+\][^{]*\{/gm), null)
  const at = rule => {
    const index = KIT_CSS.indexOf(rule)
    assert.ok(index > 0, rule)
    return index
  }
  assert.ok(at('.m-btn:where([data-variant="ghost"][data-icon-only]) {') < at('.m-btn:where([data-color="danger"]) {'))
  assert.ok(at('.m-btn:where([data-color="danger"]) {') < at('.m-btn:where([data-loading]) {'))
  assert.match(KIT_CSS, /:where\(\[data-icon-only\]\)::after \{ inset: min\(0px,/)
})

test('an app without a name still draws its icon, and hover keeps a selected row\'s fill', async () => {
  const { AppIcon } = await vite.ssrLoadModule('/src/appkit/index.js')
  assert.doesNotThrow(() => renderToStaticMarkup(h(AppIcon, { name: null })))
  assert.match(KIT_CSS, /\.m-row\[data-interactive\]:hover:not\([^)]*\[data-selected\]/)
  assert.match(KIT_CSS, /\.m-card\[data-interactive\]:hover:not\(\[data-selected\]\)/)
})
