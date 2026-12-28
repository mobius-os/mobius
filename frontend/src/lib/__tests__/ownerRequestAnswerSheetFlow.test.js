import { after, afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// The answer sheet's own handlers, driven without a DOM: its hooks and the
// real answer guard (useKeyAnswerGuard.js) run on the hook shim, and the
// chat's card stays an unrendered element whose props are the sheet's side of
// that boundary (the card's own behaviour is ownerRequestsPanel.test.js's).
// The chat API, the dialog focus trap and the chat's saved draft are recorders.
const hooksPath = '/src/components/ChatView/hooks/__tests__/react-hook-shim.mjs'
const STUBS = {
  "from '../../api/client.js'": 'sheet-api',
  "from '../../hooks/useDialogFocus.js'": 'sheet-dialog-focus',
  "from '../ChatView/composerDraft.js'": 'sheet-drafts',
  "from '../ChatView/OwnerRequestsPanel.jsx'": 'sheet-panel',
}
const vite = await createSsrRenderServer({
  plugins: [{
    name: 'answer-sheet-hooks', enforce: 'pre',
    transform(source, id) {
      if (!/\/(OwnerRequestAnswerSheet\.jsx|useKeyAnswerGuard\.js|ownerAnswerFiles\.jsx)$/.test(id)) return undefined
      let out = source.replaceAll("from 'react'", "from 'sheet-hooks'")
      for (const [from, to] of Object.entries(STUBS)) out = out.replaceAll(from, `from '${to}'`)
      return out
    },
    resolveId(id) {
      if (id === 'sheet-hooks' || Object.values(STUBS).includes(id)) return `\0${id}`
    },
    load(id) {
      if (id === '\0sheet-hooks') return `export * from '${hooksPath}'`
      if (id === '\0sheet-dialog-focus') return 'export default function useDialogFocus(options) { globalThis.__sheet.focus = options }'
      if (id === '\0sheet-panel') return 'export default function OwnerRequestsPanel() { return null }'
      if (id === '\0sheet-drafts') {
        return `export async function appendComposerDraft(chatId, rescue) {
          globalThis.__sheet.rescued.push([chatId, rescue])
          return 'Earlier text\\n' + rescue.text
        }`
      }
      if (id === '\0sheet-api') {
        return `
          export const api = { chats: {
            ownerAnswers: (chatId, body) => globalThis.__sheet.answer(chatId, body),
            detail: (chatId, options) => globalThis.__sheet.detail(chatId, options),
          } }
          export async function jsonOrThrow(response) {
            if (response.ok) return response.body
            const error = new Error('refused')
            error.status = response.status
            error.detail = response.detail
            if (typeof response.detail?.code === 'string') error.code = response.detail.code
            throw error
          }`
      }
      return undefined
    },
  }],
})
const { renderHook } = await vite.ssrLoadModule(hooksPath)
const { default: OwnerRequestAnswerSheet } =
  await vite.ssrLoadModule('/src/components/AppCanvas/OwnerRequestAnswerSheet.jsx')
after(() => vite.close())

// The guard listens on the page for visibility and resizes; nothing here
// changes them.
const page = { addEventListener() {}, removeEventListener() {}, visibilityState: 'visible' }
beforeEach(() => {
  Object.assign(globalThis, { document: page, window: page })
  globalThis.__sheet = { rescued: [], focus: null, reads: 0 }
})
afterEach(() => {
  delete globalThis.document
  delete globalThis.window
  delete globalThis.__sheet
})

const decide = {
  id: 'req-decide', key: 'ship', kind: 'question', revision: 2, prompt: 'Ship it today?',
  options: [{ id: '0', label: 'Ship today' }, { id: '1', label: 'Wait' }],
}
const tick = () => new Promise(resolve => setImmediate(resolve))

function elements(node) {
  if (!node || typeof node !== 'object') return []
  if (Array.isArray(node)) return node.flatMap(elements)
  return [node, ...elements(node.props?.children)]
}

// The sheet as the shell draws it: `finished` lists every outcome it
// reported, `drafts` every chat whose saved draft it told the shell changed.
function sheet({ answer = async () => ({ ok: true, status: 202, body: { status: 'started' } }), chat = async () => ({ owner_requests: [decide] }) } = {}) {
  globalThis.__sheet.answer = answer
  globalThis.__sheet.detail = async (chatId, options) => {
    globalThis.__sheet.reads += 1
    globalThis.__sheet.options = options
    return { ok: true, status: 200, body: await chat() }
  }
  const finished = []
  const drafts = []
  const view = renderHook(OwnerRequestAnswerSheet, {
    appName: 'Planner', themeColor: '', onFinish: outcome => finished.push(outcome),
    onChatDraftSaved: chatId => drafts.push(chatId),
    offer: { chatId: 'chat-1', chatTitle: 'Release prep', request: decide, stale: false, suggested: null },
  })
  const tree = () => view.result.current
  return {
    view, finished, drafts,
    dialog: () => tree(),
    panel: () => elements(tree()).find(node => typeof node.type === 'function' && 'onSubmitAnswers' in node.props).props,
    close: () => elements(tree()).find(node => node.type === 'button' && node.props.children === 'Close'),
    escape: () => globalThis.__sheet.focus.onClose(),
  }
}

// A key or press on the card's reply box or Submit, at `at` ms from now.
function press(at, kind = 'keydown') {
  const control = { textContent: '' }
  control.contains = node => node === control
  return { type: kind, timeStamp: performance.now() + at, repeat: false, target: control, currentTarget: control }
}

test('Enter in a reply box waits on the same stillness guard as Submit, before and after an early tap', () => {
  const view = sheet()
  try {
    const { submitGate } = view.panel()
    const keyFor = (event, handler) => { view.dialog().props[handler](event); return view.panel().submitGate(event) }
    // The card was only just drawn: Enter is not an answer yet.
    assert.equal(keyFor(press(50), 'onKeyDownCapture'), false)
    assert.ok(submitGate)
    // An early tap on Submit is refused, and an Enter right after it is too:
    // the tap started the wait again.
    assert.equal(keyFor(press(500, 'pointerdown'), 'onPointerDownCapture'), false)
    assert.equal(keyFor(press(600), 'onKeyDownCapture'), false)
    // Still for a moment, Enter answers.
    assert.equal(keyFor(press(2000), 'onKeyDownCapture'), true)
  } finally { view.view.unmount() }
})

test('once an answer is on its way, Close and Escape do nothing, and the accepted answer reports answered', async () => {
  let release
  const view = sheet({ answer: () => new Promise(resolve => { release = resolve }) })
  try {
    assert.equal(view.close().props.disabled, false)
    const sent = view.panel().onSubmitAnswers({ answers: [{ request_id: 'req-decide', revision: 2, selected: ['1'] }] })
    assert.equal(view.close().props.disabled, true)
    view.escape()
    view.close().props.onClick()
    assert.deepEqual(view.finished, [])
    release({ ok: true, status: 202, body: { status: 'started' } })
    await sent
    // Escape between the response and the card's report changes nothing.
    view.escape()
    view.panel().onSubmitAccepted(false)
    assert.deepEqual(view.finished, ['answered'])
  } finally { view.view.unmount() }
})

test('an answer the server refused leaves the sheet the owner’s to close again', async () => {
  const view = sheet({ answer: async () => ({ ok: false, status: 409, detail: { code: 'answer_invalid' } }) })
  try {
    await assert.rejects(view.panel().onSubmitAnswers({ answers: [] }))
    assert.equal(view.close().props.disabled, false)
    view.escape()
    assert.deepEqual(view.finished, ['dismissed'])
  } finally { view.view.unmount() }
})

// A Submit that got no verdict: the server's own failure, or no response at all.
const LOST = {
  'a server failure': async () => ({ ok: false, status: 503, detail: 'Restarting.' }),
  'a dropped connection': async () => { throw new TypeError('Failed to fetch') },
}
const reply = { answers: [{ request_id: 'req-decide', revision: 2, text: 'After the demo' }], cid: 'cid-1' }
const record = { role: 'user', hidden: true, cid: 'cid-1', owner_answers: [{ kind: 'question', text: 'After the demo' }] }

for (const [name, answer] of Object.entries(LOST)) {
  test(`after ${name}, a reply the chat has no record of is reported as not saved, so the card keeps it as typing`, async () => {
    let read
    const view = sheet({ answer, chat: () => new Promise(resolve => { read = resolve }) })
    try {
      const sent = view.panel().onSubmitAnswers(reply)
      const refused = assert.rejects(sent, { answersNotRecorded: true, answersRecorded: false })
      await tick()
      // Still on its way while the chat is read, for a bounded time.
      assert.equal(view.close().props.disabled, true)
      assert.ok(globalThis.__sheet.options.timeoutMs > 0)
      read({ owner_requests: [decide], messages: [{ ...record, cid: 'cid-0' }], pending_messages: [] })
      await refused
      assert.equal(globalThis.__sheet.reads, 1)
      view.close().props.onClick()
      assert.deepEqual(view.finished, ['dismissed'])
    } finally { view.view.unmount() }
  })

  test(`after ${name}, a reply the chat did record counts as answered`, async () => {
    for (const saved of [{ messages: [record] }, { messages: [], pending_messages: [record] }]) {
      const view = sheet({ answer, chat: async () => ({ owner_requests: [], ...saved }) })
      try {
        await assert.rejects(view.panel().onSubmitAnswers(reply), { answersRecorded: true, answersNotRecorded: false })
        // The card settles it as accepted; until then Close must not say otherwise.
        view.escape()
        assert.deepEqual(view.finished, [])
        view.panel().onSubmitAccepted(false)
        assert.deepEqual(view.finished, ['answered'])
      } finally { view.view.unmount() }
    }
  })

  test(`after ${name}, a chat that cannot be read leaves it unknown whether the reply was saved`, async () => {
    const view = sheet({ answer, chat: async () => { throw new TypeError('Failed to fetch') } })
    try {
      await assert.rejects(view.panel().onSubmitAnswers(reply), { answersRecorded: false, answersNotRecorded: false })
      assert.equal(view.close().props.disabled, false)
    } finally { view.view.unmount() }
  })
}

test('a chat deleted after the sheet opened ends it as stale at once; the card keeps the reply', async () => {
  const view = sheet({ answer: async () => ({ ok: false, status: 404, detail: 'Chat not found.' }) })
  try {
    // Rethrown, so the card takes its refused path, which keeps the typed reply.
    await assert.rejects(view.panel().onSubmitAnswers({ answers: [] }), { status: 404 })
    await tick()
    assert.deepEqual(view.finished, ['stale'])
    assert.equal(globalThis.__sheet.reads, 0, 'no re-read of a chat that is gone')
  } finally { view.view.unmount() }
})

test('a reply set aside by a sent option joins the chat’s saved draft and any open copy of the chat', async () => {
  const view = sheet()
  try {
    const files = [{ id: 'f1', name: 'plan.png', status: 'done', group: 'req-decide' }]
    view.panel().onRescue({ text: 'Ship after the demo', files, focus: false })
    await tick()
    assert.deepEqual(globalThis.__sheet.rescued, [['chat-1', { text: 'Ship after the demo', files }]])
    // The shell's open copy of the chat re-reads that saved draft, files too.
    assert.deepEqual(view.drafts, ['chat-1'])
  } finally { view.view.unmount() }
})

test('the card’s paperclip opens the sheet’s own file chooser, and a file its answer refused is reported', () => {
  const view = sheet()
  try {
    const { attachControl, attachRef } = view.panel()
    // A label for the sheet's file input, drawn inside the dialog.
    const input = elements(view.dialog()).find(node => node.type === 'input' && node.props.type === 'file')
    assert.ok(input)
    assert.equal(attachControl({ requestId: 'req-decide', revision: 2 }).htmlFor, input.props.id)
    // A file chosen for the entry goes to the card's own attach.
    const taken = []
    attachRef.current = (target, files) => { taken.push([target.requestId, files.map(file => file.name)]); return true }
    const choose = name => {
      attachControl({ requestId: 'req-decide', revision: 2 }).onClick({ currentTarget: {} })
      const chosen = elements(view.dialog()).find(node => node.type === 'input' && node.props.type === 'file')
      chosen.props.onChange({ target: { files: [{ name }], value: 'x' } })
    }
    choose('plan.png')
    assert.deepEqual(taken, [['req-decide', ['plan.png']]])
    assert.doesNotMatch(JSON.stringify(view.dialog()), /was not attached/)
    // One the entry could no longer take is not dropped silently.
    attachRef.current = () => false
    choose('late.png')
    assert.match(JSON.stringify(view.dialog()), /The file you chose was not attached/)
  } finally { view.view.unmount() }
})
