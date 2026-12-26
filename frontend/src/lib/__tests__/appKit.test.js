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
  assert.match(KIT_CSS, /\.m-card\[data-interactive\]:hover:not\([^)]*\[data-selected\]/)
})

test('a card keeps words, values and bold parts in one text block', async () => {
  const { Card } = await vite.ssrLoadModule('/src/appkit/index.js')
  const html = (...children) => renderToStaticMarkup(h(Card, null, ...children))
  assert.equal(html('3 links saved'), '<div class="m-card"><p class="m-card__body">3 links saved</p></div>')
  assert.equal(html(3, ' links saved'), '<div class="m-card"><p class="m-card__body">3 links saved</p></div>')
  assert.equal(html('Saved ', h('b', null, 3), ' today'), '<div class="m-card"><div class="m-card__body">Saved <b>3</b> today</div></div>')
  assert.equal(html('', h('button', null, 'Open')), '<div class="m-card"><button>Open</button></div>')
  assert.equal(html(h('p', null, 'Own')), '<div class="m-card"><p>Own</p></div>')
})

test('a disabled card is off, and a chosen row says so', async () => {
  const { Card } = await vite.ssrLoadModule('/src/appkit/index.js')
  assert.match(renderToStaticMarkup(h(Card, { onClick() {}, disabled: true }, 'x')), /^<button type="button" disabled=""/)
  assert.equal(Card.render({ as: 'a', onClick() {}, disabled: true }, null).props.onClick, undefined)
  assert.equal(renderToStaticMarkup(h(Card, { as: 'a', href: '/x', disabled: true }, h('b', null, 'x'))), '<a aria-disabled="true" class="m-card" role="link"><b>x</b></a>')
  const row = props => renderToStaticMarkup(h(ListRow, { title: 'Row', onClick() {}, ...props }))
  assert.match(row({ selected: true }), /aria-pressed="true"/)
  assert.match(row({ selected: false }), /aria-pressed="false"/)
  assert.doesNotMatch(row({}), /aria-pressed/)
  assert.doesNotMatch(row({ selected: true, role: 'option' }), /aria-pressed/)
})

test('content and state parts pass other props on, and initials keep an emoji whole', async () => {
  const { AppIcon, StatusIndicator, Alert, EmptyState, ErrorState, LoadingState } = await vite.ssrLoadModule('/src/appkit/index.js')
  for (const Part of [AppIcon, StatusIndicator, Alert, EmptyState, ErrorState, LoadingState]) {
    assert.match(renderToStaticMarkup(h(Part, { id: 'x', 'data-a': 'b' })), /^<(div|span)[^>]*id="x"[^>]*data-a="b"/)
  }
  assert.match(renderToStaticMarkup(h(AppIcon, { name: '🎵 music' })), />🎵M</)
})

test('a row\'s right side never squeezes its badges or chevron', () => {
  assert.match(KIT_CSS, /\.m-row__trail \{[^}]*min-width: min-content/)
  assert.match(KIT_CSS, /\.m-row__chevron \{ flex: none/)
  assert.match(KIT_CSS, /\.m-row__trail \.m-status \{ overflow-wrap: break-word/)
})

test('fields name their control, and a group always keeps one Tab stop', async () => {
  const { Field, SearchField, SegmentedControl, Switch, Tabs, Tab } = await vite.ssrLoadModule('/src/appkit/index.js')
  const field = child => renderToStaticMarkup(h(Field, { id: 'f', label: 'Role', hint: 'Who can edit' }, child))
  assert.doesNotMatch(field(h(SearchField, {})), /aria-label="Search"/)
  assert.match(field(h(Switch, {})), /<button[^>]*role="switch"[^>]*id="f"/)
  assert.match(field(h(SegmentedControl, { options: [{ value: 1, label: 'One' }] })), /role="radiogroup"[^>]*aria-describedby="f-hint"[^>]*aria-labelledby="f-label"/)
  const options = [{ value: 1, label: 'One', disabled: true }, { value: 2, label: 'Two' }]
  for (const value of [undefined, '', 'gone', 1, 2]) {
    assert.match(renderToStaticMarkup(h(SegmentedControl, { options, value })), /tabindex="0" data-value="2"/)
    assert.match(renderToStaticMarkup(h(Tabs, { value }, options.map(o => h(Tab, { key: o.value, ...o }, o.label)))), /tabindex="0" data-value="2"/)
  }
})

test('a field gives its id, label, hint and error to every control', async () => {
  const kit = await vite.ssrLoadModule('/src/appkit/index.js')
  const options = [{ value: 'a', label: 'A' }]
  const controls = {
    Input: {}, Textarea: {}, Select: { options }, SearchField: {}, Slider: {}, Checkbox: { label: 'Own' },
    Switch: {}, SegmentedControl: { options }, RadioGroup: { label: 'Own' },
  }
  const field = (name, props) => renderToStaticMarkup(h(kit.Field, { id: 'f', label: 'Role', hint: 'Who', error: 'Pick one' }, h(kit[name], props)))
  const own = html => html.match(/<[a-z]+[^>]* id="f"[^>]*>/)?.[0] || ''
  for (const [name, props] of [...Object.entries(controls), ['Switch', { label: 'Own' }]]) {
    assert.match(own(field(name, props)), /aria-describedby="f-hint f-error"/, name)
    assert.match(own(field(name, props)), /aria-invalid="true"/, name)
  }
  assert.match(own(field('Switch', { label: 'Own' })), /aria-labelledby="f-label [^"]+"/)
  assert.match(own(field('RadioGroup', { label: 'Own' })), /aria-labelledby="f-label [^"]+"/)
})

test('disabled controls are off, and a locked search field cannot be cleared', async () => {
  const { SearchField, SegmentedControl, RadioGroup, Radio } = await vite.ssrLoadModule('/src/appkit/index.js')
  const html = (part, ...rest) => renderToStaticMarkup(h(part, ...rest))
  assert.match(html(SearchField, { value: 'x' }), /Clear search/)
  assert.doesNotMatch(html(SearchField, { value: 'x', disabled: true }), /Clear search/)
  assert.doesNotMatch(html(SearchField, { value: 'x', readOnly: true }), /Clear search/)
  assert.match(html(SegmentedControl, { disabled: true, value: 1, options: [{ value: 1, label: 'One' }] }), /aria-disabled="true".*<button[^>]*disabled=""/)
  assert.match(html(RadioGroup, { disabled: true, 'data-a': 'b' }, h(Radio, { value: 1, label: 'One' })), /<fieldset[^>]*disabled=""[^>]*data-a="b".*<input[^>]*disabled=""/)
})

test('a tab and its panel find each other when the value has a space', async () => {
  const { Tabs, Tab, TabPanel } = await vite.ssrLoadModule('/src/appkit/index.js')
  const html = renderToStaticMarkup(h(Tabs, { idPrefix: 't', value: 'In progress' }, h(Tab, { value: 'In progress' }, 'In progress'), h(TabPanel, { value: 'In progress' }, 'x')))
  const [tab, panel] = ['tab', 'panel'].map(part => `t-${part}-In%20progress`)
  assert.ok(html.includes(`id="${tab}" aria-controls="${panel}"`))
  assert.ok(html.includes(`id="${panel}" aria-labelledby="${tab}"`))
})

test('an arrow with Alt, Ctrl or Cmd stays the browser\'s', async () => {
  const { rovingKeyDown } = await vite.ssrLoadModule('/src/appkit/internal.js')
  for (const mod of ['altKey', 'ctrlKey', 'metaKey']) {
    assert.equal(rovingKeyDown({ key: 'ArrowLeft', [mod]: true, preventDefault: assert.fail }, []), false)
  }
})

test('the 16px touch size comes after every field rule it has to beat', () => {
  assert.ok(KIT_CSS.indexOf('--m-text-input-touch') > KIT_CSS.indexOf('.m-search__input {'))
})

test('a control inside a disabled fieldset looks disabled too, and keeps an id of its own', async () => {
  const { Field, Input } = await vite.ssrLoadModule('/src/appkit/index.js')
  assert.match(KIT_CSS, /\.m-check:has\(:disabled\) \{ opacity/)
  assert.match(KIT_CSS, /\.m-switch-row:has\(\.m-switch:disabled\) \.m-switch-row__text \{ opacity/)
  assert.match(renderToStaticMarkup(h(Field, { label: 'Email', hint: 'Work' }, h(Input, { id: 'email' }))), /<input[^>]*id="email"[^>]*aria-describedby="[^"]+-hint"/)
})
