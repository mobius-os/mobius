/* The workspace keeps a chat mounted in both worlds (Standard and Builder), so
   one question card has a hidden twin. Text typed into the card on screen must
   be what the twin shows when the owner flips worlds, and the hidden twin's
   stale state must never overwrite that draft. */
import { after, afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act, StrictMode } from 'react'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: QuestionCard } = await vite.ssrLoadModule('/src/components/ChatView/QuestionCard.jsx')
const { ChatSurfaceHiddenContext } = await vite.ssrLoadModule('/src/components/ChatView/chatSurfaceHiddenContext.js')

class MemoryStorage {
  constructor() { this.values = new Map() }
  get length() { return this.values.size }
  getItem(key) { return this.values.get(key) ?? null }
  setItem(key, value) { this.values.set(key, String(value)) }
  removeItem(key) { this.values.delete(key) }
  key(index) { return [...this.values.keys()][index] ?? null }
}
let storageDescriptor
beforeEach(() => {
  storageDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: new MemoryStorage() })
})
afterEach(() => {
  unmountAll()
  if (storageDescriptor) Object.defineProperty(globalThis, 'localStorage', storageDescriptor)
  else delete globalThis.localStorage
})

const QUESTIONS = [{ header: 'Pick', question: 'Which one?', options: [{ label: 'A', description: 'First' }] }]

test('a late picker result cannot attach to a replacement draft with equal question text', async t => {
  let posts = 0
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1024 }) })
    if (options.method === 'POST') {
      posts++
      return Promise.resolve({ ok: true, json: async () => [{ name: 'current.txt', size: 3, mime_type: 'text/plain' }] })
    }
    return Promise.resolve({ ok: true })
  })
  const card = questionId => h(QuestionCard, { chatId: 'picker-chat', questionId, questions: QUESTIONS })
  const view = mount(card('old'))
  const input = view.container.querySelector('input')
  input.click = () => {}
  click(view.container.querySelector('.qcard__attach'))
  view.rerender(card('new'))
  selectFiles(input, [textFile('stale.txt')])
  await flush()
  assert.equal(posts, 0, 'old picker result starts no upload on the replacement draft')
  assert.doesNotMatch(view.container.textContent, /stale\.txt/)
  click(view.container.querySelector('.qcard__attach'))
  selectFiles(view.container.querySelector('input'), [textFile('current.txt')])
  await flush()
  assert.equal(posts, 1, 'a picker opened by the current draft still routes normally')
  assert.match(view.container.textContent, /current/)
})

test('a same-draft picker selection routes to the answer that opened it', async t => {
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1024 }) })
    if (options.method === 'POST') return Promise.resolve({ ok: true, json: async () => [{ name: 'second.txt', size: 3, mime_type: 'text/plain' }] })
    return Promise.resolve({ ok: true })
  })
  const grouped = [...QUESTIONS, { question: 'Another?', options: [{ label: 'B' }] }]
  const view = mount(h(QuestionCard, { chatId: 'route-chat', questionId: 'grouped', questions: grouped }))
  const input = view.container.querySelector('input')
  input.click = () => {}
  click(view.container.querySelectorAll('.qcard__attach')[1])
  selectFiles(input, [textFile('second.txt')])
  await flush()
  const trays = view.container.querySelectorAll('[aria-label="Files for this answer"]')
  assert.equal(trays.length, 2)
  assert.doesNotMatch(trays[0].textContent, /second/)
  assert.match(trays[1].textContent, /second/)
})

function worlds({ standardHidden, answeredMap = null }) {
  const card = hidden => h(ChatSurfaceHiddenContext.Provider, { value: hidden },
    h('section', { 'data-world': hidden ? 'hidden' : 'shown' },
      h(QuestionCard, {
        chatId: 'chat-1',
        questionId: 'q-1',
        questions: QUESTIONS,
        answeredMap,
        onAnswer: () => {},
      })))
  return h('div', null, card(standardHidden), card(!standardHidden))
}

const answerField = (view, index) => view.container.querySelectorAll('textarea')[index]
function type(textarea, text) {
  const propsKey = Object.keys(textarea).find(key => key.startsWith('__reactProps$'))
  act(() => { textarea[propsKey].onChange({ target: { value: text } }) })
}

test('text typed in one world shows in the other after a flip', () => {
  // Both copies mount before any typing, as a retained Builder world does.
  const view = mount(worlds({ standardHidden: false }))
  type(answerField(view, 0), 'my half-typed answer')

  view.rerender(worlds({ standardHidden: true }))
  assert.equal(answerField(view, 1).value, 'my half-typed answer',
    'the copy now on screen shows the draft typed in the other world')

  type(answerField(view, 1), 'edited in Builder')
  view.rerender(worlds({ standardHidden: false }))
  assert.equal(answerField(view, 0).value, 'edited in Builder',
    'returning shows the edit made in the other world')
})

test('a discarded in-flight card does not resurrect its draft after unmount', async t => {
  const posts = []
  const deletes = []
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    if (options.method === 'DELETE') deletes.push(url)
    return Promise.resolve({ ok: true })
  })
  const view = mount(worlds({ standardHidden: false }))
  type(answerField(view, 0), 'retired answer')
  selectFiles(view.container.querySelectorAll('input')[0], [textFile('retired.txt')])
  await flush()
  view.rerender(worlds({ standardHidden: false, answeredMap: { 'Which one?': 'A' } }))
  view.rerender(null)
  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'retired-server.txt', size: 3, mime_type: 'text/plain' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  assert.equal(globalThis.localStorage.getItem('qa-draft:chat-1:q-1'), null)
  assert.equal(deletes.length, 1, 'the retired late upload is discarded')
})

test('StrictMode double-invoke keeps both worlds on one shared draft', () => {
  // StrictMode mounts, tears down and remounts effects in dev. The shared
  // record must survive that cycle as one store, not split so each copy keeps
  // its own draft or drop a sibling's in-flight work.
  const view = mount(worlds({ standardHidden: false }), { wrap: node => h(StrictMode, null, node) })
  type(answerField(view, 0), 'shared under strict mode')
  assert.equal(answerField(view, 1).value, 'shared under strict mode',
    'both copies render the one record after the effects were re-invoked')
})

test('a hidden copy re-rendering never overwrites the draft', () => {
  const view = mount(worlds({ standardHidden: false }))
  type(answerField(view, 0), 'keep me')
  // Any re-render of the hidden twin (new props, a stream update) must
  // not save its stale, empty input over the owner's draft.
  view.rerender(worlds({ standardHidden: false }))
  view.rerender(worlds({ standardHidden: true }))
  view.rerender(worlds({ standardHidden: false }))
  assert.equal(answerField(view, 0).value, 'keep me')
  assert.equal(answerField(view, 1).value, 'keep me')
})

test('final unmount releases the shared draft so a later mount reads newer durable edits', () => {
  const key = 'qa-draft:chat-1:q-1'
  const view = mount(worlds({ standardHidden: false }))
  type(answerField(view, 0), 'old in-memory answer')
  assert.equal(answerField(view, 1).value, 'old in-memory answer', 'the mounted twin still shares the live draft')

  // A still-mounted copy keeps live memory. The final unmount is the boundary
  // at which storage becomes source, including edits made by another tab.
  const newer = { version: 1, answers: {}, otherTexts: { 'Which one?': 'newer durable answer' }, files: [] }
  view.rerender(worlds({ standardHidden: true }))
  assert.equal(answerField(view, 1).value, 'old in-memory answer', 'a hidden twin keeps live memory until both copies leave')
  const staleChange = reactProps(answerField(view, 0)).onChange
  const staleFileChange = reactProps(view.container.querySelector('input')).onChange
  view.rerender(null)
  globalThis.localStorage.setItem(key, JSON.stringify(newer))
  // A queued event from a detached card must not reconstruct and pin memory.
  act(() => {
    staleChange({ target: { value: 'retired callback answer' } })
    staleFileChange({ target: { files: [textFile('retired.txt')], value: '' } })
  })
  view.rerender(worlds({ standardHidden: false }))
  assert.equal(reactProps(answerField(view, 0)).value, 'newer durable answer')
  assert.equal(reactProps(answerField(view, 1)).value, 'newer durable answer')
  assert.equal(JSON.parse(globalThis.localStorage.getItem(key)).otherTexts['Which one?'], 'newer durable answer',
    'mount does not overwrite the cross-tab edit with retired memory')
})

test('an upload in flight when its copy is hidden stays with that copy', async t => {
  const posts = []
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    return Promise.resolve({ ok: true })
  })
  const view = mount(worlds({ standardHidden: false }))
  const input = view.container.querySelectorAll('input')[0]
  const propsKey = Object.keys(input).find(key => key.startsWith('__reactProps$'))
  act(() => { input[propsKey].onChange({ target: { files: [new File(['abc'], 'notes.txt', { type: 'text/plain' })], value: '' } }) })
  await act(async () => { await new Promise(resolve => setImmediate(resolve)) })
  assert.equal(posts.length, 1, 'the upload is in flight')

  // Switch worlds mid-upload; the upload finishes while this copy is hidden.
  view.rerender(worlds({ standardHidden: true }))
  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'notes.txt', size: 3, mime_type: 'text/plain' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  view.rerender(worlds({ standardHidden: false }))
  const shown = view.container.querySelectorAll('section')[0]
  assert.match(shown.textContent, /notes/, 'back in its own world, the attachment is still there')
})

test('a late upload survives both copies unmounting and reopens in its original draft', async t => {
  const posts = []
  const deletes = []
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    if (options.method === 'DELETE') deletes.push(url)
    return Promise.resolve({ ok: true })
  })
  const view = mount(worlds({ standardHidden: false }))
  type(answerField(view, 0), 'my unfinished answer')
  selectFiles(view.container.querySelectorAll('input')[0], [textFile('late.txt')])
  await flush()
  assert.equal(posts.length, 1)

  // Both retained worlds leave, then the server completes the original upload.
  view.rerender(null)
  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'late-server.txt', size: 3, mime_type: 'text/plain' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  assert.deepEqual(deletes, [], 'navigation does not discard an unfinished answer attachment')
  const saved = JSON.parse(globalThis.localStorage.getItem('qa-draft:chat-1:q-1'))
  assert.equal(saved.otherTexts['Which one?'], 'my unfinished answer')
  assert.deepEqual(saved.files.map(file => file.name), ['late-server.txt'])

  view.rerender(worlds({ standardHidden: false }))
  const reopened = answerField(view, 0)
  assert.equal(reopened[Object.keys(reopened).find(key => key.startsWith('__reactProps$'))].value, 'my unfinished answer')
  assert.match(view.container.textContent, /late-server/)
})

test('a shared image preview survives a pending remount and is revoked once when idle', async t => {
  const posts = []
  const revoked = []
  t.mock.method(URL, 'createObjectURL', () => 'blob:shared-preview')
  t.mock.method(URL, 'revokeObjectURL', url => revoked.push(url))
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    return Promise.resolve({ ok: true })
  })
  const view = mount(worlds({ standardHidden: false }))
  selectFiles(view.container.querySelectorAll('input')[0], [new File(['abc'], 'shot.png', { type: 'image/png' })])
  await flush()
  view.rerender(null)
  assert.deepEqual(revoked, [], 'a shared pending preview stays available across navigation')
  view.rerender(worlds({ standardHidden: false }))
  assert.ok(view.container.querySelector('[aria-label="Preview shot.png"]'))
  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'shot-server.png', size: 3, mime_type: 'image/png' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  assert.ok(view.container.querySelector('[aria-label="Preview shot-server.png"]'))
  view.rerender(null)
  assert.deepEqual(revoked, ['blob:shared-preview'], 'the final idle owner revokes exactly once')
})

test('oversize shared image preflight releases the idle store after its last owner leaves', async t => {
  let resolveLimit
  const revoked = []
  let posts = 0
  t.mock.method(URL, 'createObjectURL', () => 'blob:oversize-preview')
  t.mock.method(URL, 'revokeObjectURL', url => revoked.push(url))
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return new Promise(resolve => { resolveLimit = resolve })
    if (options.method === 'POST') posts++
    return Promise.resolve({ ok: true })
  })
  const view = mount(worlds({ standardHidden: false }))
  const image = new File(['abc'], 'oversize.png', { type: 'image/png' })
  Object.defineProperty(image, 'size', { value: 1025 })
  selectFiles(view.container.querySelector('input'), [image])
  view.rerender(null)
  assert.deepEqual(revoked, [], 'pending shared preview survives the last unmount')
  await act(async () => {
    resolveLimit({ ok: true, json: async () => ({ max_bytes: 1024 }) })
    await new Promise(resolve => setImmediate(resolve))
  })
  assert.equal(posts, 0)
  assert.deepEqual(revoked, ['blob:oversize-preview'], 'idle preflight revokes exactly once')
  view.rerender(worlds({ standardHidden: false }))
  assert.equal(view.container.querySelector('[aria-label="Preview oversize.png"]'), null,
    'a remount starts from the durable draft, not the retired error store')
  view.rerender(null)
  assert.deepEqual(revoked, ['blob:oversize-preview'])
})

const flush = () => act(async () => { await new Promise(resolve => setImmediate(resolve)) })
function selectFiles(input, files) {
  const propsKey = Object.keys(input).find(key => key.startsWith('__reactProps$'))
  act(() => { input[propsKey].onChange({ target: { files, value: '' } }) })
}
const textFile = name => new File(['abc'], name, { type: 'text/plain' })
const reactProps = node => node[Object.keys(node).find(key => key.startsWith('__reactProps$'))]

test('one shared pending submit locks both worlds, rejects to retry, then commits only its claimed files', async t => {
  const requests = []
  const deletes = []
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (String(url).endsWith('/media-token')) return Promise.resolve({ ok: true, json: async () => ({ token: 'inert-test-token' }) })
    if (options.method === 'DELETE') deletes.push(url)
    return Promise.resolve({ ok: true })
  })
  const seeded = [{ name: 'already-uploaded.txt', size: 3, mime_type: 'text/plain', status: 'done' }]
  globalThis.localStorage.setItem('qa-draft:chat-1:q-1', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: seeded }))
  const card = (canonical = false) => h('div', null, ...[0, 1].map(index => h('section', { key: index }, h(QuestionCard, {
    chatId: 'chat-1', questionId: 'q-1', questions: QUESTIONS,
    answeredMap: canonical ? { 'Which one?': 'canonical answer' } : undefined,
    attachments: [], // ChatView can provide an empty default before its echo.
    onAnswer: (...args) => new Promise((resolve, reject) => requests.push({ resolve, reject, args })),
  }))))
  const view = mount(card())
  type(answerField(view, 0), 'my custom answer')
  click(view.container.querySelector('section').querySelector('.qcard__submit'))
  assert.equal(requests.length, 1)
  const sections = () => view.container.querySelectorAll('section')
  for (const section of sections()) {
    assert.match(section.querySelector('.qcard__submit').textContent, /Submitting/)
    assert.equal(reactProps(section.querySelector('.qcard__attach')).disabled, true)
    assert.equal(reactProps(section.querySelector('textarea')).disabled, true)
  }
  // A stale click handler from the other mounted copy still cannot duplicate.
  click(sections()[1].querySelector('.qcard__submit'))
  selectFiles(sections()[1].querySelector('input'), [textFile('blocked.txt')])
  assert.equal(requests.length, 1)
  assert.doesNotMatch(view.container.textContent, /blocked.txt/)
  await act(async () => { requests[0].reject(new Error('synthetic rejection')); await new Promise(resolve => setImmediate(resolve)) })
  for (const section of sections()) assert.match(section.querySelector('.qcard__submit-error').textContent, /didn’t save/,
    'a rejection from either world shows its feedback in both')
  assert.equal(Boolean(reactProps(sections()[1].querySelector('.qcard__attach')).disabled), false)
  click(sections()[1].querySelector('.qcard__submit'))
  assert.equal(requests.length, 2, 'rejection unlocks one retry from either world')
  await act(async () => { requests[1].resolve({ ok: true }); await new Promise(resolve => setImmediate(resolve)) })
  await flush()
  assert.deepEqual(deletes, [], 'accepted answer claims the uploaded file without deleting it')
  assert.equal(globalThis.localStorage.getItem('qa-draft:chat-1:q-1'), null)
  assert.match(sections()[0].querySelector('.qcard__submit').textContent, /Submitted/)
  assert.match(sections()[1].querySelector('.qcard__submit').textContent, /Submitted/)
  for (const section of sections()) {
    assert.equal(reactProps(section.querySelector('textarea')).value, 'my custom answer',
      'both worlds show the acknowledged custom text before the canonical echo')
    assert.match(section.textContent, /already-uploaded/,
      'both worlds show the acknowledged attachment despite the empty default prop')
  }
  view.rerender(card(true))
  for (const section of sections()) {
    assert.equal(reactProps(section.querySelector('textarea')).value, 'canonical answer',
      'the canonical answer overrides the provisional receipt')
    assert.doesNotMatch(section.textContent, /already-uploaded/,
      'the canonical empty attachment list overrides the receipt')
  }
})

test('pending submit survives a world remount and leaves a separate question editable', async t => {
  t.mock.method(globalThis, 'fetch', url => String(url).endsWith('/media-token')
    ? Promise.resolve({ ok: true, json: async () => ({ token: 'inert-remount-token' }) })
    : Promise.resolve({ ok: true }))
  let settle
  globalThis.localStorage.setItem('qa-draft:chat-1:first', JSON.stringify({
    version: 1, answers: {}, otherTexts: {},
    files: [{ name: 'first-attached.txt', size: 3, mime_type: 'text/plain', status: 'done' }],
  }))
  const question = (id, label) => h(QuestionCard, {
    chatId: 'chat-1', questionId: id,
    questions: [{ question: `${label}?`, options: [{ label }] }],
    onAnswer: () => new Promise(resolve => { settle = resolve }),
  })
  const pair = showFirst => h('div', null,
    showFirst ? h('section', null, question('first', 'First')) : null,
    h('section', null, question('first', 'First')),
    h('section', null, question('second', 'Second')))
  const view = mount(pair(true))
  type(answerField(view, 0), 'remounted custom answer')
  click(view.container.querySelector('section').querySelector('.qcard__submit'))
  view.rerender(h('div', null, h('section', null, question('second', 'Second'))))
  view.rerender(pair(false))
  assert.match(view.container.querySelector('section').querySelector('.qcard__submit').textContent, /Submitting/)
  click(view.container.querySelectorAll('section')[1].querySelector('[role="radio"]'))
  assert.equal(reactProps(view.container.querySelectorAll('section')[1].querySelector('.qcard__submit')).disabled, false,
    'a different question stays independent')
  await act(async () => { settle({ ok: true }); await new Promise(resolve => setImmediate(resolve)) })
  await flush()
  assert.match(view.container.querySelector('section').querySelector('.qcard__submit').textContent, /Submitted/)
  assert.equal(reactProps(view.container.querySelector('section').querySelector('textarea')).value, 'remounted custom answer')
  assert.match(view.container.querySelector('section').textContent, /first-attached/)
  assert.equal(reactProps(view.container.querySelectorAll('section')[1].querySelector('.qcard__submit')).disabled, false)
})

test('a same-turn preexisting upload blocks a stale submit until it settles', async t => {
  const posts = []
  let answers = 0
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1024 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    return Promise.resolve({ ok: true })
  })
  const view = mount(h('div', null, ...[0, 1].map(index => h('section', { key: index }, h(QuestionCard, {
    chatId: 'upload-race', questionId: 'one', questions: QUESTIONS,
    onAnswer: () => { answers++; return { ok: true } },
  })))))
  const sections = view.container.querySelectorAll('section')
  click(sections[0].querySelector('[role="radio"]'))
  // Both event handlers are from the same render. The shared store receives
  // the upload before React can disable the other world's stale Submit.
  act(() => {
    const input = sections[0].querySelector('input')
    reactProps(input).onChange({ target: { files: [textFile('preexisting.txt')], value: '' } })
    reactProps(sections[1].querySelector('.qcard__submit')).onClick({ currentTarget: sections[1].querySelector('.qcard__submit') })
  })
  assert.equal(answers, 0, 'live in-flight upload blocks the stale handler')
  await flush()
  assert.equal(posts.length, 1)
  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'preexisting.txt', size: 3, mime_type: 'text/plain' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  click(sections[1].querySelector('.qcard__submit'))
  await flush()
  assert.equal(answers, 1)
})

test('the file cap counts both worlds, not one copy', async t => {
  let posts = 0
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') { posts += 1; const n = posts; return Promise.resolve({ ok: true, json: async () => [{ name: `up${n}.txt`, size: 3, mime_type: 'text/plain' }] }) }
    return Promise.resolve({ ok: true })
  })
  // Restore the shared draft one short of the 20-file card cap, as a reload would.
  const seeded = Array.from({ length: 19 }, (_, i) => ({ name: `seed${i}.txt`, size: 3, mime_type: 'text/plain', status: 'done' }))
  globalThis.localStorage.setItem('qa-draft:chat-1:q-1', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: seeded }))
  const view = mount(worlds({ standardHidden: false }))

  // One world takes the last slot; its upload is shared with the hidden twin.
  selectFiles(view.container.querySelectorAll('input')[0], [textFile('twentieth.txt')])
  await flush()
  assert.equal(posts, 1, 'the twentieth file uploads')

  // The other world now sees a full card and refuses, counting both worlds.
  selectFiles(view.container.querySelectorAll('input')[1], [textFile('twenty-first.txt')])
  await flush()
  assert.equal(posts, 1, 'the other world starts no upload past the shared cap')
  const errorB = view.container.querySelectorAll('section')[1].querySelector('.qcard__submit-error')
  assert.match(errorB.textContent, /at most 20 files/, 'the full-card message shows in the world that tried to add')
})

test('two worlds adding in the same turn never both take the last slot', async t => {
  let posts = 0
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') { posts += 1; const n = posts; return Promise.resolve({ ok: true, json: async () => [{ name: `up${n}.txt`, size: 3, mime_type: 'text/plain' }] }) }
    return Promise.resolve({ ok: true })
  })
  // One slot left, as a reload would restore it.
  const seeded = Array.from({ length: 19 }, (_, i) => ({ name: `seed${i}.txt`, size: 3, mime_type: 'text/plain', status: 'done' }))
  globalThis.localStorage.setItem('qa-draft:chat-1:q-1', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: seeded }))
  const view = mount(worlds({ standardHidden: false }))

  // Both copies add their file before any re-render. The shared list admits
  // against its live count, so the first commit already fills the slot the
  // second one would read — only one upload is admitted.
  const inputs = view.container.querySelectorAll('input')
  const propsOf = input => input[Object.keys(input).find(key => key.startsWith('__reactProps$'))]
  act(() => {
    propsOf(inputs[0]).onChange({ target: { files: [textFile('world-a.txt')], value: '' } })
    propsOf(inputs[1]).onChange({ target: { files: [textFile('world-b.txt')], value: '' } })
  })
  await flush()
  assert.equal(posts, 1, 'only one concurrent pick is admitted to the last slot')
  const errors = Array.from(view.container.querySelectorAll('.qcard__submit-error'))
    .filter(node => /at most 20 files/.test(node.textContent))
  assert.equal(errors.length, 1, 'the world that was turned away shows the full-card notice')
})

test('a submit in one world waits for an upload the other world started', async t => {
  const posts = []
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    return Promise.resolve({ ok: true })
  })
  const view = mount(worlds({ standardHidden: false }))
  // Start an upload in the world on screen, then flip before it finishes.
  selectFiles(view.container.querySelectorAll('input')[0], [textFile('deferred.txt')])
  await flush()
  assert.equal(posts.length, 1, 'the upload is in flight')

  view.rerender(worlds({ standardHidden: true }))
  const sectionB = view.container.querySelectorAll('section')[1]
  click(sectionB.querySelector('[role="radio"]'))
  const submitDisabled = () => {
    const button = sectionB.querySelector('.qcard__submit')
    const propsKey = Object.keys(button).find(key => key.startsWith('__reactProps$'))
    return button[propsKey].disabled
  }
  assert.equal(submitDisabled(), true, 'submit waits for the pending upload the other world started')

  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'deferred.txt', size: 3, mime_type: 'text/plain' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  assert.equal(submitDisabled(), false, 'submit is allowed once the shared upload finishes')
})

test('typed text survives a world flip even when both storage backends refuse writes', () => {
  const refuse = () => { throw new Error('storage is full') }
  const local = new MemoryStorage(); local.setItem = refuse
  const session = new MemoryStorage(); session.setItem = refuse
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: local })
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: session })
  try {
    const view = mount(worlds({ standardHidden: false }))
    type(answerField(view, 0), 'kept in memory')
    view.rerender(worlds({ standardHidden: true }))
    assert.equal(answerField(view, 1).value, 'kept in memory',
      'the shared in-memory draft carries the text with no storage write to lean on')
  } finally {
    delete globalThis.sessionStorage
  }
})

test('re-rendering a card as a different question switches its whole draft identity', () => {
  // The transcript keys a card's wrapper by block position, so the same card
  // can be handed a different question without remounting. Every draft-owned
  // value must switch together: the new question's own file shows and its
  // durable draft is never written with the previous question's file.
  const draftFile = name => ({ name, size: 3, mime_type: 'text/plain', status: 'done' })
  globalThis.localStorage.setItem('qa-draft:chat-1:q-1', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: [draftFile('alpha-only.txt')] }))
  globalThis.localStorage.setItem('qa-draft:chat-1:q-2', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: [draftFile('beta-only.txt')] }))
  const card = (questionId, label) => h(QuestionCard, {
    chatId: 'chat-1', questionId, onAnswer: () => {},
    questions: [{ header: label, question: `${label}?`, options: [{ label }] }],
  })

  const view = mount(card('q-1', 'One'))
  assert.match(view.container.textContent, /alpha-only/, 'the first question shows its own file')

  const writes = []
  const store = globalThis.localStorage
  const setItem = store.setItem.bind(store)
  store.setItem = (key, value) => { writes.push([key, value]); setItem(key, value) }

  view.rerender(card('q-2', 'Two'))
  assert.match(view.container.textContent, /beta-only/, 'the new question shows its own file')
  assert.doesNotMatch(view.container.textContent, /alpha-only/, 'the previous file is gone')

  const q2 = JSON.parse(globalThis.localStorage.getItem('qa-draft:chat-1:q-2'))
  assert.deepEqual(q2.files.map(file => file.name), ['beta-only.txt'], 'the new question keeps its own durable draft')
  assert.ok(!writes.some(([key, value]) => key.endsWith(':q-2') && value.includes('alpha-only')),
    'no transient write of the previous file under the new key')
  assert.ok(!writes.some(([key, value]) => key.endsWith(':q-1') && value.includes('beta-only')),
    'no transient write of the new file under the previous key')
})

test('a late upload after question identity switch saves only its origin draft', async t => {
  const posts = []
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return new Promise(resolve => posts.push(resolve))
    return Promise.resolve({ ok: true })
  })
  const card = (questionId, label) => h(QuestionCard, {
    chatId: 'chat-1', questionId, onAnswer: () => {},
    questions: [{ header: label, question: `${label}?`, options: [{ label }] }],
  })
  const view = mount(card('q-1', 'One'))
  type(answerField(view, 0), 'first answer')
  selectFiles(view.container.querySelector('input'), [textFile('first.txt')])
  await flush()
  view.rerender(card('q-2', 'Two'))
  type(answerField(view, 0), 'second answer')
  await act(async () => {
    posts[0]({ ok: true, json: async () => [{ name: 'first-server.txt', size: 3, mime_type: 'text/plain' }] })
    await new Promise(resolve => setImmediate(resolve))
  })
  const first = JSON.parse(globalThis.localStorage.getItem('qa-draft:chat-1:q-1'))
  const second = JSON.parse(globalThis.localStorage.getItem('qa-draft:chat-1:q-2'))
  assert.deepEqual(first.files.map(file => file.name), ['first-server.txt'])
  assert.deepEqual(second.files, [], 'the new question does not receive the old upload')
  assert.equal(second.otherTexts['Two?'], 'second answer')
})

test('a delayed submit after the card became another question leaves the new one untouched', async t => {
  const deletes = []
  let resolveAnswer
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'DELETE') { deletes.push(url); return Promise.resolve({ ok: true }) }
    return Promise.resolve({ ok: true })
  })
  const done = name => ({ name, size: 3, mime_type: 'text/plain', status: 'done' })
  globalThis.localStorage.setItem('qa-draft:chat-1:q-1', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: [done('alpha-only.txt')] }))
  globalThis.localStorage.setItem('qa-draft:chat-1:q-2', JSON.stringify({ version: 1, answers: {}, otherTexts: {}, files: [done('beta-only.txt')] }))
  const onAnswer = () => new Promise(resolve => { resolveAnswer = resolve })
  const card = (questionId, label) => h(QuestionCard, {
    chatId: 'chat-1', questionId, onAnswer,
    questions: [{ header: label, question: `${label}?`, options: [{ label }] }],
  })

  const view = mount(card('q-1', 'One'))
  click(view.container.querySelector('.qcard__submit'))
  await flush()
  assert.ok(resolveAnswer, 'the submit reached the answer endpoint')

  // The same card becomes a different question before the submit lands.
  view.rerender(card('q-2', 'Two'))
  assert.match(view.container.textContent, /beta-only/, 'the new question shows its own file')

  // The first question's submit now succeeds, after the switch.
  await act(async () => { resolveAnswer({ ok: true }); await new Promise(resolve => setImmediate(resolve)) })

  const q2 = JSON.parse(globalThis.localStorage.getItem('qa-draft:chat-1:q-2'))
  assert.deepEqual(q2.files.map(file => file.name), ['beta-only.txt'], 'the new question keeps its durable draft')
  assert.ok(!deletes.some(url => url.includes('beta-only')), 'the new question file is never discarded')
  assert.match(view.container.textContent, /beta-only/, 'the new question still shows its file')
  // The answered question cleaned up its own durable draft, not the new one's.
  assert.equal(globalThis.localStorage.getItem('qa-draft:chat-1:q-1'), null, 'the answered question cleared its own draft')
})

test('a delayed key-card settlement does not put the next question into submitting state', async () => {
  let settleKey
  const recorded = []
  const keyCard = {
    state: 'denied', ready: () => true,
    guard: { active: true, early: null, counts: () => true },
    settle: () => new Promise(resolve => { settleKey = resolve }),
  }
  const onAnswer = (_text, answers, questionId) => { recorded.push({ answers, questionId }) }
  const card = (questionId, label, key) => h(QuestionCard, {
    chatId: 'chat-1', questionId, onAnswer, keyCard: key,
    questions: [{ header: label, question: `${label}?`, options: [{ id: label, label }] }],
  })

  const view = mount(card('q-1', 'One', keyCard))
  click(view.container.querySelector('[role="radio"]'))
  click(view.container.querySelector('.qcard__submit'))
  assert.ok(settleKey, 'the first question is waiting for its inert settlement')

  view.rerender(card('q-2', 'Two', null))
  click(view.container.querySelector('[role="radio"]'))
  const submitDisabled = () => {
    const button = view.container.querySelector('.qcard__submit')
    return Boolean(button[Object.keys(button).find(key => key.startsWith('__reactProps$'))].disabled)
  }
  assert.equal(submitDisabled(), false, 'the new question can submit')
  const q2Before = globalThis.localStorage.getItem('qa-draft:chat-1:q-2')

  await act(async () => { settleKey(); await new Promise(resolve => setImmediate(resolve)) })
  assert.deepEqual(recorded, [{ answers: { 'One?': 'One' }, questionId: 'q-1' }],
    'the settled answer is recorded against the original question')
  assert.equal(submitDisabled(), false,
    'the old submit continuation cannot disable the next question')
  assert.equal(globalThis.localStorage.getItem('qa-draft:chat-1:q-2'), q2Before,
    'the next question keeps its selected draft')

  click(view.container.querySelector('.qcard__submit'))
  await flush()
  assert.deepEqual(recorded.map(answer => answer.questionId), ['q-1', 'q-2'],
    'the next question remains usable')
})

test('a keyless card does not resurrect a retired private chip', async t => {
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    if (url.endsWith('/upload-limits')) return Promise.resolve({ ok: true, json: async () => ({ max_bytes: 1 << 20 }) })
    if (options.method === 'POST') return Promise.resolve({ ok: true, json: async () => [{ name: 'private.txt', size: 3, mime_type: 'text/plain' }] })
    return Promise.resolve({ ok: true })
  })
  const card = chatId => h(QuestionCard, {
    chatId, questionId: 'q', onAnswer: () => {},
    questions: [{ header: 'Q', question: 'Q?', options: [{ label: 'A' }] }],
  })
  // No chat id yet: the card's draft and upload list are private to this copy.
  const view = mount(card(''))
  selectFiles(view.container.querySelector('input'), [textFile('private.txt')])
  await flush()
  assert.match(view.container.textContent, /private/, 'the keyless card holds its own chip')

  view.rerender(card('chat-x'))
  view.rerender(card(''))
  assert.doesNotMatch(view.container.textContent, /private/,
    'a later keyless card starts empty rather than resurrecting the retired chip')
})

test('revealing a copy never saves its stale input, even briefly', () => {
  const view = mount(worlds({ standardHidden: false }))
  type(answerField(view, 0), 'typed in Standard')
  const writes = []
  const store = globalThis.localStorage
  const setItem = store.setItem.bind(store)
  const removeItem = store.removeItem.bind(store)
  store.setItem = (key, value) => { writes.push(['set', key, value]); setItem(key, value) }
  store.removeItem = key => { writes.push(['remove', key]); removeItem(key) }

  view.rerender(worlds({ standardHidden: true }))
  const draftWrites = writes.filter(([, key]) => key.startsWith('qa-draft:'))
  assert.ok(draftWrites.every(([op, , value]) => op === 'set' && value.includes('typed in Standard')),
    `every save during the switch keeps the owner's text: ${JSON.stringify(draftWrites)}`)
})

test('synthetic workspace generation replacement retires text and awaited submit', async () => {
  // No redeem, credentials, uploads or transport: only the client-side
  // generation and grant-scoped inert storage change.
  const client = await vite.ssrLoadModule('/src/api/client.js')
  const workspace = await vite.ssrLoadModule('/src/lib/sharedBrowserWorkspace.js')
  const oldLocation = Object.getOwnPropertyDescriptor(globalThis, 'location')
  const oldSession = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { pathname: '/shell/shared' } })
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: new MemoryStorage() })
  try {
    client.beginSharedBrowserAuth()
    workspace.setActiveSharedBrowserGrantId('synthetic-A')
    let settle
    const recorded = []
    const card = () => h(QuestionCard, {
      chatId: 'same-chat', questionId: 'same-question', questions: QUESTIONS,
      onAnswer: () => {
        recorded.push('started')
        return new Promise(resolve => { settle = resolve })
      },
    })
    const view = mount(card())
    type(answerField(view, 0), 'old workspace text')
    click(view.container.querySelector('.qcard__submit'))
    assert.ok(settle)

    client.clearSharedBrowserSession()
    workspace.setActiveSharedBrowserGrantId('synthetic-B')
    view.rerender(card())
    assert.equal(answerField(view, 0).value, '', 'replacement starts without the old draft')
    await act(async () => { settle(); await new Promise(resolve => setImmediate(resolve)) })
    assert.deepEqual(recorded, ['started'], 'replacement starts no second submission')
    assert.equal(answerField(view, 0).value, '')

    // The generation is deliberately memory-only. A later mount in the
    // *same* workspace still reads its durable draft, as it would on reload.
    type(answerField(view, 0), 'current workspace text')
    view.rerender(null)
    client.clearSharedBrowserSession()
    workspace.setActiveSharedBrowserGrantId('synthetic-B')
    view.rerender(card())
    // The inert DOM fixture records a freshly mounted textarea's controlled
    // seed in defaultValue (the .value property appears after an edit).
    assert.equal(answerField(view, 0).defaultValue, 'current workspace text')
  } finally {
    unmountAll()
    client.clearSharedBrowserSession()
    if (oldLocation) Object.defineProperty(globalThis, 'location', oldLocation)
    else delete globalThis.location
    if (oldSession) Object.defineProperty(globalThis, 'sessionStorage', oldSession)
    else delete globalThis.sessionStorage
  }
})
