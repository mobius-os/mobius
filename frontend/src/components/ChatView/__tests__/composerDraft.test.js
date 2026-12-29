import { test } from 'node:test'
import assert from 'node:assert/strict'
import 'fake-indexeddb/auto'

import {
  _clearComposerDraftMemoryForTests,
  appendComposerDraft,
  clearComposerDraft,
  clearDurableComposerDrafts,
  consumeComposerHandoff,
  flushComposerDraftPersistence,
  persistComposerDraft,
  readComposerHandoff,
  readComposerDraft,
  readComposerDraftAsync,
  stageComposerHandoff,
} from '../composerDraft.js'
import { streamSnapshotKey } from '../streamSnapshotCache.js'

function storageStub(initial = {}) {
  const values = new Map(Object.entries(initial))
  return {
    get length() { return values.size },
    key(index) { return [...values.keys()][index] ?? null },
    getItem(key) { return values.get(key) ?? null },
    setItem(key, value) { values.set(key, String(value)) },
    removeItem(key) { values.delete(key) },
  }
}

test('persists and clears a chat draft synchronously', () => {
  const storage = storageStub()
  assert.equal(persistComposerDraft('chat-a', 'unfinished thought', [], storage), true)
  const stored = JSON.parse(storage.getItem('draft:chat-a'))
  assert.equal(stored.type, 'mobius-composer-draft')
  assert.equal(stored.version, 2)
  assert.equal(stored.input, 'unfinished thought')
  assert.equal(Number.isFinite(stored.updated_at), true)
  assert.deepEqual(readComposerDraft('chat-a', storage), {
    input: 'unfinished thought',
    attachments: [],
  })

  assert.equal(persistComposerDraft('chat-a', '', [], storage), true)
  assert.equal(storage.getItem('draft:chat-a'), null)
})

test('persists uploaded attachments with text and restores a sendable draft', () => {
  const storage = storageStub()
  const attachments = [{
    id: 'local-only',
    name: 'map.png',
    size: 1096340,
    mime_type: 'image/png',
    objectUrl: 'blob:temporary-and-non-restorable',
    status: 'done',
  }]

  assert.equal(
    persistComposerDraft('chat-map', 'What is this?', attachments, storage),
    true,
  )
  assert.deepEqual(readComposerDraft('chat-map', storage), {
    input: 'What is this?',
    attachments: [{
      name: 'map.png',
      size: 1096340,
      mime_type: 'image/png',
      status: 'done',
    }],
  })
  assert.equal(storage.getItem('draft:chat-map').includes('blob:temporary'), false)
})

test('a restored attachment survives the mount persistence pass', () => {
  const storage = storageStub()
  persistComposerDraft('chat-remount', 'Keep this', [{
    name: 'draft-note.txt', size: 16, mime_type: 'text/plain', status: 'done',
  }], storage)

  const firstMount = readComposerDraft('chat-remount', storage)
  assert.deepEqual(firstMount.attachments.map(a => a.status), ['done'])
  persistComposerDraft(
    'chat-remount', firstMount.input, firstMount.attachments, storage,
  )

  assert.deepEqual(readComposerDraft('chat-remount', storage).attachments, [{
    name: 'draft-note.txt', size: 16, mime_type: 'text/plain', status: 'done',
  }])
})

test('keeps legacy plain-text drafts readable', () => {
  const storage = storageStub({ 'draft:legacy': 'unfinished thought' })
  assert.deepEqual(readComposerDraft('legacy', storage), {
    input: 'unfinished thought',
    attachments: [],
  })
})

test('chat handoffs are exact, chat-bound, and replace stale intent', () => {
  const storage = storageStub()
  assert.equal(stageComposerHandoff('chat-a', 'Review this exactly', {
    autoSend: true,
    storage,
  }), true)
  assert.deepEqual(readComposerDraft('chat-a', storage), {
    input: 'Review this exactly',
    attachments: [],
  })
  assert.deepEqual(readComposerHandoff('chat-a', storage), {
    draft: 'Review this exactly',
    autoSendDraft: 'Review this exactly',
  })
  assert.deepEqual(readComposerHandoff('chat-b', storage), {
    draft: null,
    autoSendDraft: null,
  })

  assert.equal(stageComposerHandoff('chat-b', 'A newer destination', { storage }), true)
  consumeComposerHandoff('chat-a', 'Review this exactly', { storage })
  assert.deepEqual(readComposerHandoff('chat-b', storage), {
    draft: 'A newer destination',
    autoSendDraft: null,
  })

  // A late consumer of an older, non-sending intent cannot erase a newer
  // same-text autosend for the same chat.
  assert.equal(stageComposerHandoff('chat-b', 'A newer destination', {
    autoSend: true,
    storage,
  }), true)
  consumeComposerHandoff('chat-b', 'A newer destination', { storage })
  assert.deepEqual(readComposerHandoff('chat-b', storage), {
    draft: 'A newer destination',
    autoSendDraft: 'A newer destination',
  })
  consumeComposerHandoff('chat-b', 'A newer destination', {
    autoSend: true,
    storage,
  })
  assert.equal(storage.getItem('composer-handoff'), null)
  assert.equal(stageComposerHandoff('chat-c', '', { storage }), false)
})

test('does not restore attachments that never finished uploading', () => {
  const storage = storageStub()
  persistComposerDraft('chat-a', 'draft', [
    { name: 'ready.png', status: 'done', mime_type: 'image/png', size: 1 },
    { name: 'still-uploading.png', status: 'uploading', mime_type: 'image/png', size: 2 },
    { name: 'failed.png', status: 'error', mime_type: 'image/png', size: 3 },
    { name: 'future-state.png', status: 'processing', mime_type: 'image/png', size: 4 },
  ], storage)
  assert.deepEqual(
    readComposerDraft('chat-a', storage).attachments.map(a => a.name),
    ['ready.png'],
  )
})

test('rejects status-bearing attachments injected into a stored envelope', () => {
  const storage = storageStub({
    'draft:chat-a': JSON.stringify({
      type: 'mobius-composer-draft',
      version: 1,
      input: 'draft',
      attachments: [
        { name: 'safe.txt', size: 1, mime_type: 'text/plain' },
        { name: 'unknown.txt', status: 'processing', size: 2, mime_type: 'text/plain' },
      ],
    }),
  })
  assert.deepEqual(
    readComposerDraft('chat-a', storage).attachments.map(a => a.name),
    ['safe.txt'],
  )
})

test('quota recovery sacrifices only transient cache and keeps every owner draft', async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  const storage = storageStub()
  Object.defineProperty(globalThis, 'sessionStorage', {
    configurable: true,
    value: storage,
  })

  try {
    await clearDurableComposerDrafts()

    persistComposerDraft('chat-a', 'older owner draft')
    storage.setItem(streamSnapshotKey('running-chat'), JSON.stringify([
      { type: 'text', content: 'regenerable partial' },
    ]))

    const normalSet = storage.setItem.bind(storage)
    storage.setItem = (key, value) => {
      if (key === 'draft:chat-b' && storage.getItem(streamSnapshotKey('running-chat'))) {
        const error = new Error('full')
        error.name = 'QuotaExceededError'
        throw error
      }
      normalSet(key, value)
    }

    assert.equal(persistComposerDraft('chat-b', 'new owner draft'), true)
    assert.equal(storage.getItem(streamSnapshotKey('running-chat')), null)
    assert.equal(readComposerDraft('chat-a').input, 'older owner draft')
    assert.equal(readComposerDraft('chat-b').input, 'new owner draft')

    // If Web Storage remains unavailable even after cache reclamation, the
    // dedicated draft database still survives a document-memory reset. Rapid
    // updates are coalesced latest-wins rather than queuing one transaction per
    // keystroke.
    storage.setItem = (key, value) => {
      if (key === 'draft:chat-c') {
        const error = new Error('still full')
        error.name = 'QuotaExceededError'
        throw error
      }
      normalSet(key, value)
    }
    persistComposerDraft('chat-c', 'one')
    persistComposerDraft('chat-c', 'one two')
    persistComposerDraft('chat-c', 'one two three')
    await flushComposerDraftPersistence()

    _clearComposerDraftMemoryForTests()
    assert.equal(storage.getItem('draft:chat-c'), null)
    assert.deepEqual(await readComposerDraftAsync('chat-c'), {
      input: 'one two three',
      attachments: [],
    })

    // Session may contain an older successful write while later writes fit
    // only in IndexedDB. Even several changes inside one wall-clock tick carry
    // a strict order, so hydration selects the actual latest value.
    persistComposerDraft('chat-d', 'old session copy')
    storage.setItem = (key, value) => {
      if (key === 'draft:chat-d') {
        const error = new Error('full again')
        error.name = 'QuotaExceededError'
        throw error
      }
      normalSet(key, value)
    }
    const realNow = Date.now
    Date.now = () => 1_000
    try {
      persistComposerDraft('chat-d', 'newer durable copy')
      persistComposerDraft('chat-d', 'newest durable copy')
    } finally {
      Date.now = realNow
    }
    await flushComposerDraftPersistence()
    _clearComposerDraftMemoryForTests()
    assert.equal(readComposerDraft('chat-d').input, 'old session copy')
    assert.equal(
      (await readComposerDraftAsync('chat-d')).input,
      'newest durable copy',
    )
    assert.equal(readComposerDraft('chat-d').input, 'newest durable copy')

    clearComposerDraft('chat-d')
    await flushComposerDraftPersistence()
    _clearComposerDraftMemoryForTests()
    assert.deepEqual(await readComposerDraftAsync('chat-d'), {
      input: '',
      attachments: [],
    })

    await clearDurableComposerDrafts()
    _clearComposerDraftMemoryForTests()
    assert.deepEqual(await readComposerDraftAsync('chat-c'), {
      input: '',
      attachments: [],
    })
  } finally {
    await clearDurableComposerDrafts()
    if (previous) Object.defineProperty(globalThis, 'sessionStorage', previous)
    else delete globalThis.sessionStorage
  }
})

test('only one stored-handoff consumer may deliver the same queued Send', () => {
  const storage = storageStub()
  stageComposerHandoff('chat-a', 'One send', { autoSend: true, storage })
  assert.equal(consumeComposerHandoff('chat-b', 'One send', { autoSend: true, storage }), false)
  assert.equal(consumeComposerHandoff('chat-a', 'Different text', { autoSend: true, storage }), false)
  assert.equal(consumeComposerHandoff('chat-a', 'One send', { autoSend: true, storage }), true)
  assert.equal(consumeComposerHandoff('chat-a', 'One send', { autoSend: true, storage }), false)
  assert.equal(readComposerDraft('chat-a', storage).input, 'One send', 'claiming delivery does not delete the recoverable draft')
})

test('reload recovers an image picked while offline before Send, including a photo-only draft', async () => {
  const previous = globalThis.sessionStorage
  globalThis.sessionStorage = storageStub()
  const chat = 'chat-offline-photo'
  try {
    persistComposerDraft(chat, '', [{
      id: 'preview', name: 'photo.png', status: 'deferred',
      sourceFile: new Blob(['pixels'], { type: 'image/png' }),
    }])
    await flushComposerDraftPersistence()
    _clearComposerDraftMemoryForTests()
    assert.equal(readComposerDraft(chat).attachments.length, 0, 'Web Storage only holds metadata')
    const restored = await readComposerDraftAsync(chat)
    assert.equal(restored.attachments.length, 1)
    assert.equal(restored.attachments[0].name, 'photo.png')
    assert.equal(restored.attachments[0].status, 'deferred')
    assert.equal(await restored.attachments[0].sourceFile.text(), 'pixels')
  } finally {
    clearComposerDraft(chat)
    await flushComposerDraftPersistence()
    if (previous === undefined) delete globalThis.sessionStorage
    else globalThis.sessionStorage = previous
  }
})

test('a reply rescued for a chat that is not open joins its saved draft after the owner’s own text, with its files', async () => {
  const previous = globalThis.sessionStorage
  globalThis.sessionStorage = storageStub()
  const chat = 'chat-rescued-reply'
  try {
    persistComposerDraft(chat, 'Already typed  ', [{ id: 'f1', name: 'notes.txt', size: 4, mime_type: 'text/plain', status: 'done' }])
    await flushComposerDraftPersistence()
    _clearComposerDraftMemoryForTests()
    const combined = await appendComposerDraft(chat, {
      text: 'Use the staging bucket',
      files: [{ id: 'f2', name: 'plan.png', size: 9, mime_type: 'image/png', status: 'done', group: 'req-1' }],
    })
    assert.equal(combined, 'Already typed\nUse the staging bucket')
    const saved = readComposerDraft(chat)
    assert.equal(saved.input, combined)
    assert.deepEqual(saved.attachments.map(file => file.name), ['notes.txt', 'plan.png'])
    // An empty draft simply takes the reply.
    clearComposerDraft(chat)
    assert.equal(await appendComposerDraft(chat, { text: 'Only this' }), 'Only this')
  } finally {
    clearComposerDraft(chat)
    await flushComposerDraftPersistence()
    if (previous === undefined) delete globalThis.sessionStorage
    else globalThis.sessionStorage = previous
  }
})
