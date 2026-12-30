import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook, useRef } from './react-hook-shim.mjs'
import useComposerDraftState from '../useComposerDraftState.js'
import useVoiceInput from '../../useVoiceInput.js'
import { readComposerDraft } from '../../composerDraft.js'

// The browser's recognition and the app's own dictation, spoken to alike.
const ENGINES = {
  browser() {
    const sessions = []
    globalThis.window = {
      SpeechRecognition: class {
        constructor() { sessions.push(this) }
        start() {}
        abort() {}
      },
    }
    sessions.say = (text, session = sessions.at(-1)) => {
      const result = { 0: { transcript: text, confidence: 1 }, isFinal: false }
      session.onresult({ resultIndex: 0, results: [result] })
    }
    return sessions
  },
  app() {
    const sessions = []
    globalThis.window = {
      MobiusNative: {
        startDictation: (listener) => { sessions.push(listener); return Promise.resolve(true) },
        stopDictation: () => Promise.resolve(true),
      },
    }
    sessions.say = (text, session = sessions.at(-1)) => session({ type: 'text', text })
    return sessions
  },
}

// The box and dictation wired as ChatView wires them.
function mountBox(t, engine, chatId) {
  const previous = { storage: globalThis.sessionStorage, frame: globalThis.requestAnimationFrame }
  const values = new Map()
  globalThis.sessionStorage = {
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, String(value)) },
    removeItem: (key) => { values.delete(key) },
  }
  globalThis.requestAnimationFrame = () => 0
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const speech = ENGINES[engine]()
  const hook = renderHook(() => {
    const dictationRef = useRef(null)
    const draft = useComposerDraftState({ chatId, hidden: false, inputRef: { current: null }, dictationRef })
    const voice = useVoiceInput({
      onTranscript: draft.handleComposerInputChange,
      inputRef: { current: { get value() { return draft.inputValueRef.current } } },
    })
    dictationRef.current = voice.acceptEdit
    return { draft, voice }
  })
  t.after(() => {
    hook.unmount()
    t.mock.timers.reset()
    delete globalThis.window
    globalThis.requestAnimationFrame = previous.frame
    if (previous.storage === undefined) delete globalThis.sessionStorage
    else globalThis.sessionStorage = previous.storage
  })
  return {
    speech,
    get draft() { return hook.result.current.draft },
    get voice() { return hook.result.current.voice },
  }
}

for (const engine of Object.keys(ENGINES)) {
  test(`${engine} dictation: a refused send put back while recording is kept, and the next words follow it`, t => {
    const box = mountBox(t, engine, `refused-${engine}`)
    box.voice.startVoice()
    const before = box.speech.at(-1)
    // ChatView's restoreComposerAfterFailedSend.
    box.draft.restoreComposerText('the original long message', { preserveFailedAttempt: true })
    box.speech.say('late words', before)
    assert.equal(box.draft.input, 'the original long message', 'a result already in flight cannot replace it')

    t.mock.timers.runAll()
    assert.equal(box.voice.listening, true)
    box.speech.say('next words')
    assert.equal(box.draft.input, 'the original long message next words')
    assert.equal(readComposerDraft(`refused-${engine}`).input, 'the original long message next words')
  })

  test(`${engine} dictation: a delivered message cleared from the box does not come back with the next words`, t => {
    const box = mountBox(t, engine, `delivered-${engine}`)
    box.draft.rememberFailedAttempt({
      cid: 'cid-1', draftIdentity: 'draft-1', text: 'delivered after all', attachments: [],
    })
    box.draft.restoreComposerText('delivered after all', { preserveFailedAttempt: true })
    box.voice.startVoice()
    assert.equal(box.draft.reconcileFailedAttempt([{ role: 'user', cid: 'cid-1', content: 'delivered after all' }], []), 'durable')
    t.mock.timers.runAll()
    box.speech.say('next words')
    assert.equal(box.draft.input, 'next words')
  })

  test(`${engine} dictation: an edit or added text while recording stays, and dictation's own words restart nothing`, t => {
    const box = mountBox(t, engine, `edited-${engine}`)
    box.voice.startVoice()
    box.speech.say('first words')
    box.speech.say('first words here')
    t.mock.timers.runAll()
    assert.equal(box.speech.length, 1, 'the same session is still listening')

    box.draft.handleComposerInputChange('first words here\nadded from outside')
    t.mock.timers.runAll()
    assert.equal(box.speech.length, 2)
    box.speech.say('and more')
    assert.equal(box.draft.input, 'first words here\nadded from outside and more')
  })
}
