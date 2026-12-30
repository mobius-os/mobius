// Queued messages are edited in the chat box; the tray only points there,
// and the chat box's primary button saves the open one.
import { test, after } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { click, fire, mount, unmountAll } from './mountedRender.js'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: QueuedMessages } = await vite.ssrLoadModule('/src/components/ChatView/QueuedMessages.jsx')
const { PrimaryAction } = await vite.ssrLoadModule('/src/components/ChatView/ChatInputBar.jsx')
const { composerDraftPreview, composerHistoryKeyHint } = await vite.ssrLoadModule('/src/components/ChatView/ComposerHistoryStrip.jsx')

const items = [
  { cid: 'q1', content: 'Then check the dark theme' },
  { cid: 'q2', content: 'Also update the changelog' },
]

const markup = node => node.nodeType === 3 ? node.textContent : `<${node.tagName.toLowerCase()}${
  [...node.attributes].map(([name, value]) => ` ${name}="${value}"`).join('')}>${
  node.childNodes.map(markup).join('')}</${node.tagName.toLowerCase()}>`
// Several messages start as one line; this is the tray with its list opened.
function openedList(props) {
  // A person's picture is read through the shell's query cache.
  const { container } = mount(createElement(QueryClientProvider, { client: new QueryClient() }, createElement(QueuedMessages, props)))
  click(container.querySelector('.queued__hdr'))
  const html = container.childNodes.map(markup).join('')
  unmountAll()
  return html
}

test('several queued messages start as one line, and a second one closes the list', () => {
  const view = mount(createElement(QueuedMessages, { items: [items[0]], turnActive: true }))
  const rows = () => view.container.querySelectorAll('[role="listitem"]').length
  const header = () => view.container.querySelector('.queued__hdr')
  const show = shown => view.rerender(createElement(QueuedMessages, { items: shown, turnActive: true }))
  assert.equal(rows(), 1, 'one message shows itself')
  show(items)
  assert.equal(rows(), 0)
  assert.match(header().textContent, /2 queued/)
  assert.equal(header().getAttribute('aria-expanded'), 'false')
  click(header())
  assert.equal(rows(), 2, 'a tap lists them')
  show([...items, { cid: 'q3', content: 'And publish it' }])
  assert.equal(rows(), 3, 'a list the owner opened stays open as more arrive')
  show([])
  show(items)
  assert.equal(rows(), 0, 'the next queue starts closed again')
  unmountAll()
})

test('the queued message open in the chat box offers Stop editing instead of the pencil', () => {
  const html = openedList({ items, inComposerCid: 'q2' })
  assert.match(html, /queued__row queued__row--in-composer[^>]*>[\s\S]*Also update the changelog[\s\S]*<button[^>]*class="queued__in-composer"[^>]*>Stop editing<\/button>/)
  assert.equal(html.match(/aria-label="Edit queued message"/g)?.length, 1,
    'only the other row keeps its pencil')
})

test('a shared chat shows whose queued message is someone else\'s and offers its controls only to whoever may use them', () => {
  const shared = [
    { cid: 'g1', content: 'From alice', _author: { role: 'guest', handle: '@alice', member: 'm1' } },
    { cid: 'o1', content: 'From the owner', _author: { role: 'owner', handle: '@sam', member: null } },
  ]
  const asBob = openedList({ items: shared, viewer: { role: 'guest', handle: '@bob' } })
  assert.match(asBob, /queued__author-picture" role="img" aria-label="@alice"/)
  assert.match(asBob, /queued__author-picture" role="img" aria-label="@sam"/)
  assert.doesNotMatch(asBob, /Edit queued message|Cancel queued message/)
  const asOwner = openedList({ items: shared })
  assert.match(asOwner, /queued__author-picture" role="img" aria-label="@alice"/)
  assert.equal(asOwner.match(/aria-label="Edit queued message"/g)?.length, 1, 'only her own row has a pencil')
  assert.equal(asOwner.match(/aria-label="Cancel queued message"/g)?.length, 2)
  // Only the owner sends queued rows into the running turn; a guest never does.
  const steering = { items: shared, steerActive: true }
  assert.equal(openedList(steering)
    .match(/aria-label="Send this queued message now"/g)?.length, 2)
  assert.doesNotMatch(openedList({ ...steering, viewer: { role: 'guest', handle: '@alice' } }),
    /Send this queued message now/)
})

test('the tray never renders its own editor', () => {
  const html = openedList({ items })
  assert.doesNotMatch(html, /<textarea/)
  assert.equal(html.match(/aria-label="Edit queued message"/g)?.length, 2)
})

test('the row open in the chat box offers no Send now, which would skip the edit there', () => {
  const html = openedList({ items, inComposerCid: 'q2', steerActive: true })
  assert.equal(html.match(/aria-label="Send this queued message now"/g)?.length, 1,
    'only the other row can be sent now')
  assert.match(html, /queued__row--in-composer(?:(?!queued__row ).)*Stop editing/s)
  assert.doesNotMatch(html, /queued__row--in-composer(?:(?!queued__row ).)*queued__steer/s)
})

function primaryButton(props) {
  return renderToStaticMarkup(createElement(PrimaryAction, {
    sending: false, listening: false, hasInput: true, hasUploading: false,
    showSteer: false, steerReady: true, submissionBlocked: false,
    questionBlocked: false, onSubmit() {}, onStop() {}, onSteer() {},
    onToggleVoice() {}, ...props,
  }))
}

test('dictation stays reachable beside Send, Stop and Steer', () => {
  for (const [label, props] of [
    ['Send', {}],
    ['Stop', { sending: true, hasInput: false }],
    ['Send queued message now', { sending: true, hasInput: false, showSteer: true }],
  ]) {
    const html = primaryButton(props)
    assert.match(html, /aria-label="Voice input"/)
    assert.ok(html.includes(`aria-label="${label}"`), label)
  }
  assert.match(primaryButton({ sending: true, hasInput: false, listening: true }), /aria-label="Stop recording"/)
})

test('an open queued message can be saved while a question waits or the draft uploads', () => {
  const save = /<button[^>]*aria-label="Save queued message"[^>]*>/
  for (const blocked of [
    { questionBlocked: true },
    { hasUploading: true },
    { submissionBlocked: true },
    { sending: true, hasInput: false, showSteer: true },
  ]) {
    const html = primaryButton({ savesQueued: true, ...blocked })
    assert.match(html, save, JSON.stringify(blocked))
    assert.doesNotMatch(html.match(save)[0], /disabled/, JSON.stringify(blocked))
  }
  assert.match(primaryButton({ savesQueued: true, listening: true }), /aria-label="Stop recording"/,
    'dictation keeps its own stop button')
  assert.match(primaryButton({ questionBlocked: true }), /aria-label="Stop"/,
    'a draft still waits for the question card')
  assert.match(primaryButton({ hasUploading: true }), /aria-label="Send"[^>]*disabled/,
    'a draft still waits for its uploads')
})

test('a guest is offered Stop only for a turn guests alone started', () => {
  const stop = /aria-label="Stop"/
  assert.match(primaryButton({ sending: true, hasInput: false }), stop)
  assert.doesNotMatch(primaryButton({ sending: true, hasInput: false, stopOffered: false }), stop)
  assert.doesNotMatch(primaryButton({ questionBlocked: true, stopOffered: false }), stop)
  assert.match(primaryButton({ sending: true, hasInput: false, stopOffered: false }), /aria-label="Voice input"/)
})

test('a held queue is sent from its tray while the empty composer keeps the mic', () => {
  const sendHeld = /<button[^>]*aria-label="Send queued messages"[^>]*>/
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items: items.map(row => ({ ...row, held: true })), onSendHeld() {},
  }))
  assert.match(html, sendHeld)
  assert.match(html, /Waiting for you — sends when you send/)
  assert.doesNotMatch(renderToStaticMarkup(createElement(QueuedMessages, { items })), sendHeld,
    'an ordinary queue has no send-all control')
  assert.match(primaryButton({ hasInput: false }), /aria-label="Voice input"/,
    'dictation stays reachable')
})

test('held rows never claim to send after a running turn', () => {
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items: items.map(row => ({ ...row, held: true })), turnActive: true,
  }))
  assert.match(html, /Waiting for you — sends when you send/)
  assert.doesNotMatch(html, /after the current turn/)
  assert.doesNotMatch(html, /aria-label="Send queued messages"/)
})

test('a shared-browser guest sees the held queue waiting for the owner, with no send', () => {
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items: items.map(row => ({ ...row, held: true })), sharedGuest: true,
  }))
  assert.match(html, /Waiting for the owner to send/)
  assert.doesNotMatch(html, /aria-label="Send queued messages"/)
})

test('the strip counts the draft\'s files, which stay with the draft', () => {
  assert.equal(composerDraftPreview('Then deploy it', 2), 'Then deploy it · 2 files')
  assert.equal(composerDraftPreview('', 1), '1 file')
  assert.equal(composerDraftPreview('Then deploy it'), 'Then deploy it')
})

test('screen readers learn that ↑ browses history, and how to move and leave once browsing', () => {
  assert.match(composerHistoryKeyHint({ hasEntries: true }), /Up arrow opens/)
  assert.match(composerHistoryKeyHint({ hasEntries: true, browsing: true }), /Up and Down[\s\S]*Escape returns to your draft/)
  assert.equal(composerHistoryKeyHint({ hasEntries: false }), null, 'nothing to browse, nothing to announce')
  assert.equal(composerHistoryKeyHint({ hasEntries: true, touch: true }), null, 'touch input has no arrow keys')
})


test('a queued preview is the first line of the text, and says when more follows', async () => {
  const { queuedPreview } = await import('../queuedPreview.js')

  assert.deepEqual(queuedPreview('hi'), { preview: 'hi', multiline: false })
  assert.deepEqual(queuedPreview('first\nsecond'), { preview: 'first …', multiline: true })
  assert.deepEqual(queuedPreview('\nfirst\n'), { preview: 'first', multiline: false }, 'blank edges are not more text')
  assert.equal(queuedPreview('x'.repeat(300)).preview.length, 300, 'the row cuts it to its own width')
})


test('a queued message that is only a picture shows its file name, never a blank row', () => {
  const picture = { name: 'image.png', size: 30000, mime_type: 'image/png' }
  const sentForm = { cid: 'q1', content: '', attachments: [picture] }
  // Once the server has the message, its text is only the hidden file manifest.
  const storedForm = {
    cid: 'q2',
    content: '\n\n[Files in this session:\n- image.png → /data/chats/c/uploads/image.png (image/png, 30 KB)]',
    attachments: [picture],
  }
  for (const item of [sentForm, storedForm]) {
    const html = renderToStaticMarkup(createElement(QueuedMessages, { items: [item] }))
    assert.match(html, /queued__files queued__files--only[^>]*>[\s\S]*image\.png/, item.cid)
    assert.doesNotMatch(html, /queued__text/, `${item.cid} has no text to show`)
  }
})

test('a queued message with text and files keeps its text and counts the files after it', () => {
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items: [{
      cid: 'q1',
      content: 'Check this layout',
      attachments: [{ name: 'a.png' }, { name: 'b.png' }, { name: 'c.png' }],
    }],
  }))
  assert.match(html, /queued__text[^>]*>Check this layout[\s\S]*queued__files" title="a\.png \+2 more"[^>]*>[\s\S]*aria-hidden="true">3<\/span><span class="chat__sr-only">a\.png \+2 more/,
    'the count is shown and the names stay reachable')
})

test('a rejected picture-only message still says it was kept, beside its file', () => {
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items: [{ cid: 'q1', content: '', attachments: [{ name: 'image.png' }], recoveryAvailable: true }],
  }))
  assert.match(html, /Send rejected\. Your message is kept here\.[\s\S]*queued__files--only[\s\S]*image\.png/)
})

test('a queued message without files shows no file label', async () => {
  const { queuedFilesLabel } = await import('../queuedPreview.js')
  assert.equal(queuedFilesLabel(undefined), '')
  assert.equal(queuedFilesLabel([]), '')
  assert.equal(queuedFilesLabel([{ name: 'one.pdf' }]), 'one.pdf')
  assert.doesNotMatch(
    openedList({ items }),
    /queued__files/,
  )
})

test('a message queued during a turn is not captioned as waiting for the owner', () => {
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items: [{ ...items[0], held: true }, items[1]], turnActive: true,
  }))
  assert.match(html, /1 waiting for you; the rest send after this turn/)
})

test('a queued edit shows the strip only after a failed save, and speaks through one status region', async () => {
  const { default: ComposerHistoryStrip } = await vite.ssrLoadModule('/src/components/ChatView/ComposerHistoryStrip.jsx')
  const render = props => renderToStaticMarkup(createElement(ComposerHistoryStrip, props))
  const queued = { kind: 'queued', queuedNumber: 1, queuedCount: 1 }
  const region = /^<span class="chat__sr-only" role="status" aria-live="polite">([^<]*)<\/span>/
  assert.equal(render({ position: null }).match(region)?.[1], '', 'present and empty outside history')
  const editing = render({ position: queued })
  assert.equal(editing.match(region)?.[1], 'Editing queued message 1 of 1. Enter saves it, Esc goes back',
    'opening a queued message is spoken')
  assert.doesNotMatch(editing, /chat__history-strip/, 'and nothing is shown')
  assert.equal(render({ position: queued, touch: true }).match(region)?.[1],
    'Editing queued message 1 of 1. Send saves it')
  const saving = render({ position: queued, saving: true })
  assert.equal(saving.match(region)?.[1], 'Editing queued message 1 of 1. Saving…', 'a save is spoken')
  assert.doesNotMatch(saving, /chat__history-strip/, 'the tray row shows it, so the box never jumps')
  const failed = render({ position: queued, note: 'Could not save' })
  assert.equal(failed.match(region)?.[1], 'Editing queued message 1 of 1. Could not save')
  assert.match(failed, /chat__history-strip--warn/, 'a failed save is shown too')
  assert.equal(failed.match(/role="status"/g).length, 1, 'the visible strip is not a second region')
  const sent = render({ position: { kind: 'sent', draft: 'Then deploy it' } })
  assert.match(sent, /class="chat__history-strip"[\s\S]*Earlier message/, 'browsing earlier messages keeps its strip')
  assert.equal(sent.match(region)?.[1],
    'Earlier message. Enter sends it again, Esc goes back. Draft kept: Then deploy it', 'and says the draft is kept')
  assert.equal(render({ position: { kind: 'started' } }).match(region)?.[1],
    'This message already started. Your text is kept, so you can send it as a new message.',
    'a title that ends its own sentence gets no second period')
})

test('a collapsed tray still shows the row open in the chat box and its Stop editing', () => {
  const stops = []
  const tray = inComposerCid => createElement(QueuedMessages, {
    items, inComposerCid, onStopEditing: fromKeyboard => stops.push(fromKeyboard),
  })
  const view = mount(tray(null))
  const rows = () => view.container.querySelectorAll('[role="listitem"]')
  const header = () => view.container.querySelector('.queued__hdr')
  assert.equal(rows().length, 0, 'several start closed')

  view.rerender(tray('q2'))
  assert.equal(header().getAttribute('aria-expanded'), 'false', 'the tray stays collapsed')
  assert.match(header().textContent, /showing only the message in the chat box/, 'and says what it still shows')
  assert.equal(rows().length, 1, 'only the row in the chat box')
  assert.match(rows()[0].textContent, /Also update the changelog[\s\S]*Stop editing/)
  const stop = view.container.querySelector('.queued__in-composer')
  fire(stop, 'onClick', { detail: 1 })
  fire(stop, 'onClick', { detail: 0 })
  assert.deepEqual(stops, [false, true],
    'reachable while collapsed; only a keyboard press asks for focus back')

  view.rerender(tray(null))
  assert.equal(rows().length, 0, 'it is closed again after the edit')
  unmountAll()
})

test('while its save runs, the row says Saving… and Stop editing is disabled', () => {
  const html = renderToStaticMarkup(createElement(QueuedMessages, {
    items, inComposerCid: 'q2', inComposerSaving: true,
  }))
  assert.match(html, /<button[^>]*class="queued__in-composer"[^>]*disabled=""[^>]*>Saving…<\/button>/)
  assert.doesNotMatch(html, /Stop editing/, 'it cannot stop a save already sent')
  const settled = renderToStaticMarkup(createElement(QueuedMessages, { items, inComposerCid: 'q2' }))
  assert.match(settled, /<button type="button" class="queued__in-composer" title="[^"]*">Stop editing<\/button>/,
    'enabled again once the save settles')
})

test('one ordinary queued message is a single row; a wait the owner must know about gets the header', () => {
  const tray = props => renderToStaticMarkup(createElement(QueuedMessages, { items: [items[0]], turnActive: true, ...props }))
  const single = tray({})
  assert.doesNotMatch(single, /queued__hdr/)
  assert.match(single, /class="chat__sr-only">Sends after this turn: <\/span>/, 'the reason is still spoken')
  assert.match(tray({ items }), /queued__hdr[\s\S]*2 queued/)
  const opens = openedList({ items: [{ ...items[0], attachments: [{ name: 'a.png' }] }, items[1]] })
  assert.match(opens, /<button[^>]*class="queued__toggle"/)
  assert.doesNotMatch(opens, /chevron/, 'neither a message that opens nor the header carries an arrow')
  assert.match(tray({ turnActive: false, online: false }), /queued__hdr[\s\S]*Will send when you reconnect/)
  assert.match(tray({ items: [{ ...items[0], held: true }] }), /queued__hdr[\s\S]*Waiting for you/)
})
