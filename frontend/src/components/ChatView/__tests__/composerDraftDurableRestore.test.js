import { test } from 'node:test'
import assert from 'node:assert/strict'
import 'fake-indexeddb/auto'
import { renderHook } from '../hooks/__tests__/react-hook-shim.mjs'
import {
  _clearComposerDraftMemoryForTests,
  clearComposerDraft,
  flushComposerDraftPersistence,
  persistComposerDraft,
  readComposerDraftAsync,
} from '../composerDraft.js'
import useComposerDraftState from '../hooks/useComposerDraftState.js'

function storageStub() {
  const values = new Map()
  return {
    get length() { return values.size },
    key(index) { return [...values.keys()][index] ?? null },
    getItem(key) { return values.has(key) ? values.get(key) : null },
    setItem(key, value) { values.set(key, String(value)) },
    removeItem(key) { values.delete(key) },
  }
}

const settle = () => new Promise(resolve => setImmediate(resolve))

// A new tab (or a quota-failed session write) leaves the draft only in the
// owner-draft database. A focus handoff re-reads the stored draft one frame
// after mount, which can land before that database answers: the re-read finds
// nothing yet and must not write that emptiness back over the durable draft.
test('re-reading the stored draft before durable hydration keeps the IndexedDB draft', async () => {
  const previousStorage = globalThis.sessionStorage
  const storage = storageStub()
  globalThis.sessionStorage = storage
  const chatId = 'durable-only-restore'
  const text = 'Recovered from the independent durable draft'
  try {
    persistComposerDraft(chatId, text)
    await flushComposerDraftPersistence()
    storage.removeItem(`draft:${chatId}`)
    _clearComposerDraftMemoryForTests()

    const hook = renderHook(() => useComposerDraftState({
      chatId,
      hidden: false,
      inputRef: { current: null },
    }))
    assert.equal(hook.result.current.input, '', 'nothing is known synchronously yet')
    hook.result.current.restoreDurableDraft()
    await flushComposerDraftPersistence()

    for (let i = 0; i < 100 && hook.result.current.input !== text; i++) await settle()
    assert.equal(hook.result.current.input, text, 'durable hydration still applies')
    hook.unmount()

    _clearComposerDraftMemoryForTests()
    storage.removeItem(`draft:${chatId}`)
    assert.equal((await readComposerDraftAsync(chatId)).input, text,
      'the durable draft was not deleted')
  } finally {
    clearComposerDraft(chatId)
    await flushComposerDraftPersistence()
    if (previousStorage === undefined) delete globalThis.sessionStorage
    else globalThis.sessionStorage = previousStorage
  }
})
