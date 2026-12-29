/* A chat pane shows one helper preview at a time, docked beside a wide chat or
   as a sheet over a narrow one, and resizing across that width never redoes
   the dialog's focus handling. Only the preview's HTTP boundary and the pane's measured
   width are stubbed; no backend or browser layout is involved. */
import { after, afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act, useRef, useState } from 'react'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { TEST_MODEL_REGISTRY } from './modelRegistryRender.js'

const API_STUB = '\0docking-http'
const vite = await createSsrRenderServer({ plugins: [{
  name: 'docking-http', enforce: 'pre',
  resolveId: (source, importer) => /\/(HelperPreview\.jsx|useChatPreview\.js)$/.test(importer || '')
    && source.endsWith('/api/client.js') ? API_STUB : null,
  // A helper's recorded conversation, or a helper chat's paged detail.
  load: id => id === API_STUB
    ? `export const apiFetch = async (url, ...args) => globalThis.__dockingRead ? globalThis.__dockingRead(url, ...args)
      : ({ ok: true, status: 200, json: async () => url.includes('/helpers/')
        ? { status: 'completed', provider: 'codex', blocks: [] }
        : { offset: 0, total: 0, running: false, helper_status: 'completed', messages: [] } })`
    : null,
}] })
after(() => vite.close())
const { default: HelperResultCard } = await vite.ssrLoadModule('/src/components/ChatView/HelperResultCard.jsx')
const { default: SubagentChips } = await vite.ssrLoadModule('/src/components/ChatView/SubagentChips.jsx')
const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
const { default: HelperPanelHost, loadHelperPreview } = await vite.ssrLoadModule('/src/components/ChatView/HelperPanelHost.jsx')
// As once the chat is idle: a row opens its panel in the tap's own commit.
await loadHelperPreview()
const { default: useDialogFocus } = await vite.ssrLoadModule('/src/hooks/useDialogFocus.js')
const client = new QueryClient()
client.setQueryData(['models', 'registry'], TEST_MODEL_REGISTRY)
after(() => client.clear())

// The pane's ResizeObserver, driven by hand.
let observers = []
const priorObserver = globalThis.ResizeObserver
beforeEach(() => {
  observers = []
  globalThis.ResizeObserver = class {
    constructor(callback) { this.callback = callback; observers.push(this) }
    observe(target) { this.target = target }
    disconnect() { observers = observers.filter(observer => observer !== this) }
  }
})
// Reduced motion closes a narrow sheet at once, without its exit slide.
beforeEach(() => { window.matchMedia = query => ({ matches: query.includes('reduce') }) })
afterEach(() => {
  unmountAll()
  globalThis.ResizeObserver = priorObserver
  delete globalThis.__dockingRead
  delete window.matchMedia
})

const helper = (id, name, status = 'completed') => ({ id, delegation_id: id, task_key: name, provider: 'codex', status })
// The same helper as a Möbius helper with its own chat.
const chatHelper = (id, name, status = 'completed') => ({ ...helper(id, name, status), child_chat_id: `chat-${id}` })
const dialogs = () => document.body.querySelectorAll('[role="dialog"]')
const rowNamed = (root, name) => root.querySelectorAll('button').find(node => node.getAttribute('aria-label')?.startsWith(`${name}:`))
const closeButton = () => dialogs()[0].querySelectorAll('button').find(node => node.getAttribute('aria-label') === 'Close conversation preview')
const flush = () => act(async () => {})

function mountPane(width, { transcript = [], foot = [], subagent = null, panel = null } = {}) {
  const hostRef = { current: null }
  const composerRef = { current: null }
  const chat = ({ transcript, foot, subagent }) => h(HelperPanelHost, { chatId: 'parent', hostRef, composerRef },
    h('div', { className: 'chat', ref: node => { hostRef.current = node } },
    panel,
    h('div', { className: 'chat__scroll' },
      transcript.map(event => h(HelperResultCard, { key: event.id, event, chatId: 'parent' })),
      subagent && h(SubagentChips, { subagent, chatId: 'parent' })),
    h('div', { className: 'chat__foot' },
      h(WaitingChip, { chatId: 'parent', helpers: foot }),
      h('textarea', { 'aria-label': 'Message', ref: composerRef })),
  ))
  const view = mount(chat({ transcript, foot, subagent }), { wrap: node => h(QueryClientProvider, { client }, node) })
  view.rerenderRows = rows => view.rerender(chat({ transcript, foot, subagent, ...rows }))
  const pane = view.container.querySelector('.chat')
  pane.clientWidth = width
  const resize = async next => {
    pane.clientWidth = next
    await act(async () => { for (const observer of observers) if (observer.target === pane) observer.callback([]) })
  }
  return { view, pane, resize, composer: pane.querySelector('textarea') }
}

function footRow(pane, name) {
  const fold = pane.querySelector('.chat__handoff-summary').querySelector('button')
  if (fold.getAttribute('aria-expanded') === 'false') click(fold)
  return rowNamed(pane, name)
}

for (const [kind, row] of [['a recorded conversation', helper], ['its own chat', chatHelper]]) {
test(`opening another helper in the same pane replaces its preview, whichever row opens it (${kind})`, async () => {
  const { pane } = mountPane(1200, {
    transcript: [row('one', 'Survey'), row('two', 'Draft')],
    foot: [row('three', 'Check', 'running')],
  })
  click(rowNamed(pane, 'Survey'))
  await flush()
  assert.equal(dialogs().length, 1)
  assert.match(dialogs()[0].textContent, /Survey/)
  assert.ok(pane.querySelector('.integrated-chat-layer--dock'), 'a wide pane docks the preview, leaving its rows usable')

  click(rowNamed(pane, 'Draft'))
  await flush()
  assert.equal(dialogs().length, 1, 'a second transcript row replaces the preview instead of stacking another')
  assert.match(dialogs()[0].textContent, /Draft/)

  click(footRow(pane, 'Check'))
  await flush()
  assert.equal(dialogs().length, 1, 'the in-progress row takes the same single preview')
  assert.match(dialogs()[0].textContent, /Check/)

  click(rowNamed(pane, 'Survey'))
  await flush()
  assert.equal(dialogs().length, 1)
  assert.match(dialogs()[0].textContent, /Survey/, 'a row replaced earlier can open again')
  click(closeButton())
  assert.equal(dialogs().length, 0, 'closing the preview reveals no older one underneath')
})

test(`closing a preview that replaced another returns focus to the row that opened it (${kind})`, async () => {
  const { pane } = mountPane(1200, { transcript: [row('one', 'Survey'), row('two', 'Draft')] })
  const survey = rowNamed(pane, 'Survey')
  const draft = rowNamed(pane, 'Draft')
  survey.focus()
  click(survey)
  await flush()
  draft.focus()
  click(draft)
  await flush()
  assert.match(dialogs()[0].textContent, /Draft/)
  assert.ok(document.activeElement === closeButton(), 'the replacing preview takes focus')
  click(closeButton())
  assert.ok(document.activeElement === draft, 'focus returns to Draft, not to the row of the preview it replaced')
})

test(`closing a preview whose row has left returns focus to the composer (${kind})`, async () => {
  const { view, pane, composer } = mountPane(1200, { foot: [row('one', 'Check', 'running')] })
  const check = footRow(pane, 'Check')
  check.focus()
  click(check)
  await flush()
  view.rerenderRows({ foot: [] })
  assert.equal(check.isConnected, false, 'the opening row has left the tray')
  assert.equal(dialogs().length, 1, 'the preview stays open')
  click(closeButton())
  assert.equal(dialogs().length, 0)
  assert.ok(document.activeElement === composer, 'focus goes to the chat composer, not to the detached row')
})
}

test('a helper above the composer rises over its chat and its own row takes it down, at any width', async () => {
  for (const width of [390, 1200]) {
    const { view, pane } = mountPane(width, { foot: [helper('one', 'Survey', 'running'), helper('two', 'Draft', 'running')] })
    const survey = footRow(pane, 'Survey')
    assert.equal(survey.getAttribute('aria-expanded'), 'false')
    click(survey)
    await flush()
    assert.ok(pane.querySelector('.integrated-chat-layer--rise'), `rises from the card at ${width}px`)
    assert.equal(survey.getAttribute('aria-expanded'), 'true')
    assert.equal(closeButton(), undefined, 'the row is the way back, so there is no separate Close')
    click(survey)
    assert.equal(dialogs().length, 0)
    assert.equal(survey.getAttribute('aria-expanded'), 'false')

    // Folding the list the conversation rose from takes it down too.
    click(survey)
    await flush()
    click(pane.querySelector('.chat__handoff-summary').querySelector('button'))
    assert.equal(dialogs().length, 0)
    view.unmount()
  }
})

test('a transcript row leaves the preview it already shows alone', async () => {
  const { pane } = mountPane(1200, { transcript: [helper('one', 'Survey')] })
  click(rowNamed(pane, 'Survey'))
  await flush()
  const [shown] = dialogs()
  click(rowNamed(pane, 'Survey'))
  await flush()
  assert.equal(dialogs().length, 1)
  assert.ok(dialogs()[0] === shown, 'the same preview, not a fresh one')
})

test('a tap on the row while its conversation sinks raises it again', async () => {
  window.matchMedia = () => ({ matches: false })
  const { pane } = mountPane(390, { foot: [helper('one', 'Survey', 'running'), helper('two', 'Draft', 'running')] })
  const survey = footRow(pane, 'Survey')
  click(survey)
  await flush()
  click(pane.querySelector('.integrated-chat__scrim'))
  assert.equal(survey.getAttribute('aria-expanded'), 'false', 'the row knows at once')
  assert.ok(pane.querySelector('.integrated-chat-layer--leaving'))
  click(survey)
  await flush()
  assert.equal(survey.getAttribute('aria-expanded'), 'true')
  assert.equal(pane.querySelector('.integrated-chat-layer--leaving'), null)
})

for (const width of [390, 1200]) {
test(`changing helpers above the composer never returns to the previous row (${width}px)`, async () => {
  const { pane } = mountPane(width, { foot: [helper('one', 'Survey', 'running'), helper('two', 'Draft', 'running')] })
  const [survey, draft] = [footRow(pane, 'Survey'), footRow(pane, 'Draft')]
  document.body.focus()
  click(survey)
  await flush()
  click(draft)
  await flush()
  assert.equal(dialogs().length, 1)
  assert.match(dialogs()[0].textContent, /Draft/)
  assert.deepEqual([survey, draft].map(row => row.getAttribute('aria-expanded')), ['false', 'true'])
  assert.ok(document.activeElement === document.body, 'nothing was focused, so nothing is')
  // Focus the preview held goes to the row that takes over.
  dialogs()[0].focus()
  click(survey)
  await flush()
  assert.ok(document.activeElement === survey)
})
}

test('Escape closes a raised helper from the message box, its row or the page, but not from elsewhere', async () => {
  const listeners = new Set()
  const { addEventListener, removeEventListener } = document
  document.addEventListener = (type, listener) => { if (type === 'keydown') listeners.add(listener) }
  document.removeEventListener = (_type, listener) => { listeners.delete(listener) }
  const escape = target => act(() => {
    for (const listener of [...listeners]) listener({ key: 'Escape', target, defaultPrevented: false, preventDefault() {} })
  })
  try {
    const { pane, composer } = mountPane(390, { foot: [helper('one', 'Survey', 'running'), helper('two', 'Draft', 'running')] })
    const survey = footRow(pane, 'Survey')
    for (const from of [composer, survey, document.body]) {
      from.focus()
      click(survey)
      await flush()
      escape(pane.querySelector('.chat__scroll'))
      assert.equal(dialogs().length, 1)
      escape(from)
      assert.equal(dialogs().length, 0)
      assert.ok(document.activeElement === from, 'focus stays where the reader had it')
    }
  } finally { Object.assign(document, { addEventListener, removeEventListener }) }
})

// Each helper's read: its own transcript, or a failure for the one named.
function readsByHelper(failing) {
  globalThis.__dockingRead = async url => {
    const id = decodeURIComponent(url.split('/').at(-1))
    if (id === failing) return { ok: false, status: 500 }
    return { ok: true, status: 200, json: async () => ({ status: 'completed', provider: 'codex', blocks: [
      { type: 'tool', tool: 'Read', status: 'done', input: `notes-of-${id}.txt` },
    ] }) }
  }
}

// Raised from the foot, the shown helper's own row closes it.
for (const [caller, options, rowFor, closer] of [
  // Two working helpers fold into the summary line; the reader unfolds it.
  ['the in-progress list', { foot: [helper('one', 'Survey', 'running'), helper('two', 'Draft', 'running')] },
    footRow, footRow],
  ['a background-helper list', { subagent: {
    one: { description: 'Survey', status: 'done', summary: 'done' },
    two: { description: 'Draft', status: 'done', summary: 'done' },
  } }, (pane, name) => pane.querySelectorAll('button').find(node => node.getAttribute('aria-label') === `Open ${name} conversation`),
  closeButton],
]) {
  test(`switching helpers within ${caller} starts a fresh preview with the right transcript and return target`, async () => {
    readsByHelper('two')
    const { pane } = mountPane(1200, options)
    const survey = rowFor(pane, 'Survey')
    const draft = rowFor(pane, 'Draft')
    survey.focus()
    click(survey)
    await flush()
    assert.match(dialogs()[0].textContent, /Survey/)
    assert.match(dialogs()[0].textContent, /notes-of-one/, 'the first helper\'s transcript loads')
    draft.focus()
    click(draft)
    await flush()
    assert.equal(dialogs().length, 1)
    assert.match(dialogs()[0].textContent, /Draft/)
    assert.doesNotMatch(dialogs()[0].textContent, /notes-of-one/, 'a failed read never leaves the previous helper\'s transcript under the new title')
    assert.ok(dialogs()[0].querySelector('.integrated-chat__notice--error'), 'the failed read shows as an error')
    click(closer(pane, 'Draft'))
    assert.equal(dialogs().length, 0)
    assert.ok(document.activeElement === draft, 'closing returns focus to the row that opened this helper')
  })
}

// A chat-level panel such as the chat summary: modal, opened on demand.
let openPanel = () => {}
function ChatPanel() {
  const [shown, setShown] = useState(false)
  openPanel = () => setShown(true)
  return shown ? h(ChatPanelDialog) : null
}
function ChatPanelDialog() {
  const containerRef = useRef(null)
  const closeRef = useRef(null)
  useDialogFocus({ containerRef, initialFocusRef: closeRef, onClose: () => {} })
  return h('div', { className: 'chat-summary__overlay' },
    h('div', { ref: containerRef, role: 'dialog', 'aria-label': 'Chat summary' },
      h('button', { ref: closeRef, type: 'button' }, 'Close summary')))
}

test('narrowing the pane never blocks a chat panel opened over the docked preview', async () => {
  const { pane, resize } = mountPane(1200, { transcript: [helper('one', 'Survey')], panel: h(ChatPanel) })
  click(rowNamed(pane, 'Survey'))
  await flush()
  act(() => openPanel())
  await flush()
  const summary = pane.querySelector('.chat-summary__overlay')
  const summaryClose = summary.querySelector('button')
  assert.ok(document.activeElement === summaryClose, 'the summary takes focus over the docked preview')
  assert.equal(pane.querySelector('.integrated-chat-layer').inert, true, 'the summary blocks the preview')
  await resize(900)
  assert.notEqual(summary.inert, true, 'the narrowed preview leaves the newer summary usable')
  assert.equal(pane.querySelector('.chat__scroll').inert, true, 'while still covering the rest of its chat')
  assert.ok(document.activeElement === summaryClose, 'focus stays in the summary')
})

for (const width of [1200, 900]) {
  test(`Escape closes a ${width >= 1000 ? 'docked' : 'narrow'} preview after a click inside its transcript`, async t => {
    const listeners = new Set()
    t.mock.method(document, 'addEventListener', (type, listener) => { if (type === 'keydown') listeners.add(listener) })
    t.mock.method(document, 'removeEventListener', (type, listener) => { listeners.delete(listener) })
    const { pane } = mountPane(width, { transcript: [helper('one', 'Survey')] })
    click(rowNamed(pane, 'Survey'))
    await flush()
    const dialog = dialogs()[0]
    // A click on non-interactive text focuses the nearest focusable ancestor.
    assert.equal(dialog.getAttribute('tabindex'), '-1', 'the dialog itself can hold focus without being a tab stop')
    dialog.focus()
    const event = { key: 'Escape', target: document.activeElement, shiftKey: false, preventDefault() {} }
    act(() => { for (const listener of [...listeners]) listener(event) })
    assert.equal(dialogs().length, 0)
  })

  test(`a click in a ${width >= 1000 ? 'docked' : 'narrow'} transcript keeps keyboard scrolling and Escape`, async t => {
    const listeners = new Set()
    t.mock.method(document, 'addEventListener', (type, listener) => { if (type === 'keydown') listeners.add(listener) })
    t.mock.method(document, 'removeEventListener', (type, listener) => { listeners.delete(listener) })
    const { pane } = mountPane(width, { transcript: [helper('one', 'Survey')] })
    click(rowNamed(pane, 'Survey'))
    await flush()
    const body = dialogs()[0].querySelector('.integrated-chat__scroll')
    // Text inside the scroller focuses the scroller, so the browser scrolls it.
    assert.equal(body.getAttribute('tabindex'), '0', 'the scrolling transcript takes focus from a click')
    body.focus()
    const event = { key: 'Escape', target: document.activeElement, shiftKey: false, preventDefault() {} }
    act(() => { for (const listener of [...listeners]) listener(event) })
    assert.equal(dialogs().length, 0)
  })
}

// A local dialog in another workspace pane, standing in for any pane-scoped
// dialog (an update review, an image lightbox).
function PaneDialog({ onClose }) {
  const containerRef = useRef(null)
  const boundaryRef = useRef(null)
  useDialogFocus({ containerRef, onClose, modal: false, inertBoundaryRef: boundaryRef })
  return h('div', { ref: boundaryRef, className: 'pane-b' },
    h('div', { ref: containerRef, role: 'dialog', 'aria-label': 'Other pane' }, h('button', { type: 'button' }, 'Inside')))
}

test('an open docked preview leaves a dialog in another pane its own Escape', async t => {
  const listeners = new Set()
  t.mock.method(document, 'addEventListener', (type, listener) => { if (type === 'keydown') listeners.add(listener) })
  t.mock.method(document, 'removeEventListener', (type, listener) => { listeners.delete(listener) })
  const press = target => {
    const event = { key: 'Escape', target, shiftKey: false, preventDefault() {} }
    act(() => { for (const listener of [...listeners]) listener(event) })
  }
  let otherClosed = 0
  const other = mount(h(PaneDialog, { onClose: () => { otherClosed += 1 } }))
  const { pane } = mountPane(1200, { transcript: [helper('one', 'Survey')] })
  click(rowNamed(pane, 'Survey'))
  await flush()
  assert.equal(dialogs().length, 2, 'the docked preview opened after the other pane\'s dialog')
  const inside = other.container.querySelector('button')
  inside.focus()
  press(inside)
  assert.equal(otherClosed, 1, 'Escape inside the other pane\'s dialog closes it although the preview is newer')
  assert.equal(pane.querySelectorAll('[role="dialog"]').length, 1, 'and leaves the preview open')
  press(pane.querySelector('.integrated-chat__close'))
  assert.equal(pane.querySelectorAll('[role="dialog"]').length, 0, 'Escape inside the preview still closes the preview')
  assert.equal(otherClosed, 1)
})

test('a focused composer keeps its focus while a docked pane resizes, and crossing the width threshold never bounces focus to the opener', async () => {
  const { pane, resize, composer } = mountPane(1200, { transcript: [helper('one', 'Survey')] })
  const opener = rowNamed(pane, 'Survey')
  const openerFocus = opener.focus
  let openerFocused = 0
  opener.focus = function () { openerFocused += 1; return openerFocus.call(this) }
  opener.focus()
  openerFocused = 0
  click(opener)
  await flush()
  const dialog = dialogs()[0]
  assert.ok(document.activeElement === closeButton(), 'opening focuses the preview')
  assert.notEqual(composer.closest('.chat__foot').inert, true, 'a docked preview blocks nothing')

  composer.focus()
  await resize(1100)
  assert.ok(document.activeElement === composer, 'the reader keeps typing while the pane stays wide')

  await resize(900)
  assert.ok(dialogs()[0] === dialog, 'narrowing keeps the same dialog open')
  assert.ok(!pane.querySelector('.integrated-chat-layer--dock'), 'a narrow pane covers its chat')
  assert.equal(composer.closest('.chat__foot').inert, true, 'the covered chat is blocked')
  assert.ok(document.activeElement === closeButton(), 'focus the cover would strand moves into the preview')

  await resize(1200)
  assert.ok(dialogs()[0] === dialog)
  assert.notEqual(composer.closest('.chat__foot').inert, true, 'widening unblocks the chat again')
  assert.ok(document.activeElement === closeButton(), 'widening leaves focus where the reader has it')
  composer.focus()
  await resize(1000)
  await resize(1400)
  await flush()
  assert.ok(document.activeElement === composer, 'resizes that stay docked never pull focus from the composer')
  assert.equal(openerFocused, 0, 'no resize restores focus to the opener as if the dialog had closed')

  click(closeButton())
  assert.ok(document.activeElement === opener, 'closing still returns focus to the row that opened it')
})
