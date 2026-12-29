import { test } from 'node:test'
import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'

import {
  browserSpeechEngine,
  SpeechWorkerRuntime,
  releaseBrowserSpeechEngine,
} from '../speech/speechWorkerEngine.js'
import { SPEECH_RUNTIME } from '../speech/speechWorkerAsset.js'
import {
  SPEECH_PITCH_WORKLET_PATH,
  SPEECH_PITCH_WORKLET_URL,
  SPEECH_PITCH_WORKLET_VERSION,
} from '../speech/speechPitchAsset.js'
import {
  DEFAULT_SPEECH_ENGINE_ID,
  DEFAULT_SPEECH_MODEL_ID,
  publicSpeechEngine,
  publicSpeechModel,
  speechEngine,
  speechModel,
  speechModelLoadSnapshot,
  speechModelPackages,
  speechModels,
  SPEECH_MODEL_ORIGINS,
  SPEECH_MODEL_STORAGE_LIMITS,
} from '../speech/speechModels.js'
import { POCKET_TTS_ASSETS } from '../speech/speechModelAssets.js'
import {
  removeSpeechEngine,
  selectSpeechModel,
  speechModelCatalog,
  speechPlaybackCatalog,
} from '../speech/speechModelStore.js'
import { openSpeechModelsCapability } from '../speech/speechModelsProviderRuntime.js'
import { SpeechGenerationOwnership } from '../speech/speechGenerationOwnership.js'

function runtimeWithWorker() {
  const messages = []
  const runtime = new SpeechWorkerRuntime()
  runtime.worker = {
    postMessage(value, transfer = []) { messages.push({ value, transfer }) },
  }
  return { runtime, messages }
}

function memoryStorage(initial = {}) {
  const values = new Map(Object.entries(initial))
  return {
    getItem(key) { return values.get(key) ?? null },
    setItem(key, value) { values.set(key, value) },
    removeItem(key) { values.delete(key) },
  }
}

function missingSpeechAssets() {
  return {
    cacheStorage: {
      async keys() { return [] },
      async open() { throw new Error('missing partitions must not be opened') },
    },
    cryptoImpl: webcrypto,
    origin: 'https://mobius.test',
    storageManager: {},
  }
}

function readySpeechAssetsFor(modelId) {
  const chunks = new Map()
  for (const pkg of speechModelPackages(speechModel(modelId))) {
    for (const asset of pkg.assets) {
      asset.chunks.forEach((chunk, index) => {
        chunks.set(`${pkg.key}/${asset.id}/${index}`, chunk)
      })
    }
  }
  const cache = {
    async match(value) {
      const url = typeof value === 'string' ? value : value.url
      const path = new URL(url).pathname.split('/').map(decodeURIComponent)
      const chunk = chunks.get(`${path.at(-4)}/${path.at(-2)}/${path.at(-1)}`)
      if (!chunk) return undefined
      return new Response('', {
        headers: {
          'Content-Length': String(chunk.bytes),
          'X-Mobius-SHA256': chunk.sha256,
        },
      })
    },
    async delete() { throw new Error('valid cached chunks must not be deleted') },
  }
  return {
    cacheStorage: {
      async keys() { return ['mobius-device-assets-v1-speech-v2'] },
      async open() { return cache },
    },
    cryptoImpl: webcrypto,
    origin: 'https://mobius.test',
    storageManager: {},
  }
}

function runSpeechModelsOperation(input, storage) {
  return new Promise((resolve, reject) => {
    openSpeechModelsCapability({
      appId: 61,
      input,
      declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
      storage,
      channel: { ready() {}, event() {}, result: resolve, error: reject },
    })
  })
}

test('a frame reader receives one model chunk at a time', async () => {
  const events = []
  let firstChunk
  let secondChunk
  const receivedFirst = new Promise((resolve) => { firstChunk = resolve })
  const receivedSecond = new Promise((resolve) => { secondChunk = resolve })
  let control
  const result = new Promise((resolve, reject) => {
    control = openSpeechModelsCapability({
      appId: 61,
      input: { operation: 'read', modelId: DEFAULT_SPEECH_MODEL_ID },
      declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
      dependencies: readySpeechAssetsFor(DEFAULT_SPEECH_MODEL_ID),
      channel: {
        ready() {},
        event(name, value) {
          if (name === 'manifest') control.control('start')
          if (name !== 'chunk') return
          events.push(value)
          if (events.length === 1) firstChunk()
          if (events.length === 2) secondChunk()
        },
        result: resolve,
        error: reject,
      },
    })
  })

  await receivedFirst
  await new Promise((resolve) => setImmediate(resolve))
  assert.equal(events.length, 1)

  control.control('chunk-accepted')
  await receivedSecond
  assert.equal(events.length, 2)

  control.control('cancel')
  await assert.rejects(result, (error) => error.name === 'AbortError')
})

test('speech model selection exposes only the public catalog contract', () => {
  const selected = speechModel(DEFAULT_SPEECH_MODEL_ID)
  assert.equal(selected.id, 'pocket-tts-english-george')
  assert.equal(selected.engineId, DEFAULT_SPEECH_ENGINE_ID)
  assert.equal(speechModels().length, 7 * 6)
  assert.equal(speechModel('missing'), null)
  assert.deepEqual(Object.keys(publicSpeechModel(selected)).sort(), [
    'cloned', 'copyId', 'description', 'engine', 'engineId', 'id', 'language', 'name', 'profileBytes',
    'sampleRate', 'sharedBytes', 'storedBytes', 'voice',
  ])
  assert.deepEqual(publicSpeechEngine(speechEngine(DEFAULT_SPEECH_ENGINE_ID)), {
    id: DEFAULT_SPEECH_ENGINE_ID,
    name: 'Pocket TTS · English',
    delivery: 'device',
    languages: ['English'],
    storedBytes: 69_810_024,
    cloning: false,
  })
  assert.deepEqual(publicSpeechEngine(speechEngine('pocket-tts-german')), {
    id: 'pocket-tts-german',
    name: 'Pocket TTS · German',
    delivery: 'device',
    languages: ['German'],
    storedBytes: 69_810_969,
    cloning: false,
  })
})

test('speech models download from the public versioned Voice release', () => {
  for (const [file, asset] of Object.entries(POCKET_TTS_ASSETS)) {
    assert.equal(
      asset.url,
      `https://github.com/mobius-os/app-voice/releases/download/models-v3/${file}`,
    )
  }
})

test('every speech model url is on a shell-owned reviewed origin', () => {
  for (const asset of Object.values(POCKET_TTS_ASSETS)) {
    assert.ok(SPEECH_MODEL_ORIGINS.includes(new URL(asset.url).origin), asset.url)
  }
})

test('speech playback catalog projects only the active ready voice', async () => {
  const active = await speechPlaybackCatalog({
    storage: memoryStorage(),
    dependencies: readySpeechAssetsFor(DEFAULT_SPEECH_MODEL_ID),
  })
  const missing = await speechPlaybackCatalog({
    storage: memoryStorage(),
    dependencies: missingSpeechAssets(),
  })

  assert.deepEqual(active, {
    activeModel: {
      id: DEFAULT_SPEECH_MODEL_ID,
      name: 'George',
      language: 'English',
      sampleRate: 24_000,
    },
    playback: {
      pitchPreserving: true,
      workletUrl: SPEECH_PITCH_WORKLET_URL,
    },
  })
  assert.deepEqual(Object.keys(active), ['activeModel', 'playback'])
  assert.equal('engines' in active, false)
  assert.equal('models' in active, false)
  assert.deepEqual(missing, {
    activeModel: null,
    playback: {
      pitchPreserving: true,
      workletUrl: SPEECH_PITCH_WORKLET_URL,
    },
  })
})

test('pitch-preserving speech worklet registers and compensates a faster source', async (t) => {
  const OriginalProcessor = globalThis.AudioWorkletProcessor
  const originalRegister = globalThis.registerProcessor
  const originalSampleRate = globalThis.sampleRate
  const messages = []
  let registration
  globalThis.sampleRate = 48_000
  globalThis.AudioWorkletProcessor = class {
    constructor() {
      this.port = { postMessage: message => messages.push(message) }
    }
  }
  globalThis.registerProcessor = (name, Processor) => { registration = { name, Processor } }
  t.after(() => {
    globalThis.AudioWorkletProcessor = OriginalProcessor
    globalThis.registerProcessor = originalRegister
    if (originalSampleRate === undefined) delete globalThis.sampleRate
    else globalThis.sampleRate = originalSampleRate
  })

  await import(new URL(`../../../public/${SPEECH_PITCH_WORKLET_PATH}`, import.meta.url))

  assert.equal(SPEECH_PITCH_WORKLET_VERSION, '2.1.1')
  assert.equal(registration.name, 'soundtouch-processor')
  assert.equal(typeof registration.Processor, 'function')

  const processor = new registration.Processor({
    processorOptions: { sampleBufferType: 'circular' },
  })
  const rendered = []
  let phase = 0
  const sourceStep = 2 * Math.PI * 660 / globalThis.sampleRate
  for (let block = 0; block < 750; block += 1) {
    const input = new Float32Array(128)
    for (let frame = 0; frame < input.length; frame += 1) {
      input[frame] = Math.sin(phase) * 0.25
      phase += sourceStep
    }
    const output = new Float32Array(128)
    processor.process([[input]], [[output]], {
      pitch: Float32Array.of(1),
      pitchSemitones: Float32Array.of(0),
      playbackRate: Float32Array.of(1.5),
    })
    rendered.push(...output)
  }

  const firstAudible = rendered.findIndex(sample => Math.abs(sample) > 0.02)
  assert.ok(firstAudible >= 0)
  let positiveCrossings = 0
  let previous = rendered[firstAudible]
  for (let index = firstAudible + 1; index < rendered.length; index += 1) {
    const sample = rendered[index]
    if (previous <= 0 && sample > 0) positiveCrossings += 1
    previous = sample
  }
  const audibleSeconds = (rendered.length - firstAudible) / globalThis.sampleRate
  const restoredFrequency = positiveCrossings / audibleSeconds
  assert.ok(Math.abs(restoredFrequency - 440) < 2,
    `expected 440 Hz after pitch compensation, received ${restoredFrequency.toFixed(2)} Hz`)

  const metrics = messages.filter(message => message.type === 'metrics')
  assert.ok(metrics.length >= 2)
  assert.equal(metrics.at(-1).underrunCount, metrics.at(-2).underrunCount,
    'the real processor must stop underrunning after its bounded warm-up')
})

test('voices reuse their language engine and keep profile manifests distinct', () => {
  const available = speechModels()
  const packagesByEngine = new Map()
  for (const model of available) {
    const [shared, profile] = speechModelPackages(model)
    if (packagesByEngine.has(model.engineId)) assert.equal(shared, packagesByEngine.get(model.engineId))
    else packagesByEngine.set(model.engineId, shared)
    assert.match(profile.key, new RegExp(model.id.replace(/^pocket-tts-/, '')))
    assert.deepEqual(speechModelLoadSnapshot(model.id).assetBytes, {
      ...Object.fromEntries(shared.assets.map((asset) => [asset.id, asset.bytes])),
      voice: model.profileBytes,
    })
  }
})

test('model store reports a missing shared model and refuses to select it', async () => {
  const options = {
    dependencies: {
      cacheStorage: {
        async keys() { return [] },
        async open() { throw new Error('missing partitions must not be opened') },
      },
      cryptoImpl: webcrypto,
      origin: 'https://mobius.test',
      storageManager: {},
    },
  }
  const catalog = await speechModelCatalog(options)
  assert.equal(catalog.activeModelId, DEFAULT_SPEECH_MODEL_ID)
  assert.deepEqual(catalog.engines.map(({ languages, state }) => ({ languages, state })), [
    { languages: ['English'], state: 'missing' },
    { languages: ['Dutch'], state: 'missing' },
    { languages: ['French'], state: 'missing' },
    { languages: ['German'], state: 'missing' },
    { languages: ['Italian'], state: 'missing' },
    { languages: ['Portuguese'], state: 'missing' },
    { languages: ['Spanish'], state: 'missing' },
  ])
  assert.equal(catalog.models.length, 7 * 6)
  assert.ok(catalog.models.every((model) => model.state === 'missing'))
  assert.ok(catalog.models.every((model) => model.profileState === 'missing'))
  await assert.rejects(
    selectSpeechModel(DEFAULT_SPEECH_MODEL_ID, options),
    (error) => error.code === 'not_installed',
  )
})

test('removing a language engine clears its active voice and remains safe when already absent', async () => {
  const storage = memoryStorage({ 'mobius:speech:active-model:v1': DEFAULT_SPEECH_MODEL_ID })
  const result = await removeSpeechEngine(DEFAULT_SPEECH_ENGINE_ID, {
    storage,
    declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
    dependencies: {
      cacheStorage: {
        async keys() { return [] },
        async open() { throw new Error('an absent partition must not be opened') },
      },
      cryptoImpl: webcrypto,
      origin: 'https://mobius.test',
      storageManager: {},
    },
  })

  assert.equal(result.state, 'missing')
  assert.equal(storage.getItem('mobius:speech:active-model:v1'), null)
})

test('worker chunk transfer stays pending until the worker acknowledges ownership', async () => {
  const { runtime, messages } = runtimeWithWorker()
  let settled = false
  const bytes = new ArrayBuffer(8)
  const accepted = runtime.sendChunk({
    assetId: 'model', index: 0, offset: 0, bytes,
  }).then(() => { settled = true })
  await Promise.resolve()
  assert.equal(settled, false)
  assert.equal(messages[0].transfer[0], bytes)
  runtime.onMessage({ type: 'chunk-accepted', chunkId: messages[0].value.chunkId })
  await accepted
  assert.equal(settled, true)
})

// The engine must load its worker from a served same-origin URL. Building one
// from a blob: URL instead would need `blob:` in the shell's script-src, and
// without it the worker never loads at all.
test('the engine starts its worker from the served same-origin asset', (t) => {
  const OriginalWorker = globalThis.Worker
  const urls = []
  const terminated = []
  globalThis.Worker = class FakeWorker {
    constructor(url) { this.url = url; urls.push(url) }
    postMessage() {}
    terminate() { terminated.push(this.url) }
  }
  t.after(() => { globalThis.Worker = OriginalWorker })

  const runtime = new SpeechWorkerRuntime()
  t.after(() => runtime.dispose())
  runtime.ensureWorker(SPEECH_RUNTIME)
  runtime.ensureWorker(SPEECH_RUNTIME)

  assert.deepEqual(urls, ['/speech/phonon-tts-worker.js'], 'a second request reuses the running worker')
  assert.deepEqual(terminated, [])
})

test('a worker that never loaded is reported as unavailable, not as memory pressure', async (t) => {
  const OriginalWorker = globalThis.Worker
  globalThis.Worker = class FakeWorker {
    postMessage() {}
    terminate() {}
  }
  t.after(() => { globalThis.Worker = OriginalWorker })

  const runtime = new SpeechWorkerRuntime()
  t.after(() => runtime.dispose())
  const worker = runtime.ensureWorker(SPEECH_RUNTIME)
  const pending = runtime.generate('Hello')
  // A script that never ran fires a bare Event: no message, no error object.
  worker.onerror({})

  await assert.rejects(pending, (error) => (
    error.message.includes(SPEECH_RUNTIME.worker)
    && /security policy/.test(error.message)
    && !/close other tabs/i.test(error.message)
  ))
})

test('worker generation forwards audio and settles only its matching request', async () => {
  const { runtime, messages } = runtimeWithWorker()
  const audio = []
  const result = runtime.generate('Hello', { onChunkSync: (samples) => audio.push(samples) })
  const requestId = messages[0].value.requestId
  const samples = new Float32Array([0.25])
  runtime.onMessage({ type: 'audio', requestId, samples })
  runtime.onMessage({ type: 'generate-complete', requestId: 'another-request' })
  await Promise.resolve()
  assert.deepEqual(audio, [samples])
  runtime.onMessage({ type: 'generate-complete', requestId })
  await result
})

test('a synchronous audio consumer failure cancels and settles worker generation', async () => {
  const { runtime, messages } = runtimeWithWorker()
  const result = runtime.generate('Hello', {
    onChunkSync() { throw new Error('audio consumer failed') },
  })
  const requestId = messages[0].value.requestId

  runtime.onMessage({ type: 'audio', requestId, samples: new Float32Array([0.25]) })

  await assert.rejects(result, /audio consumer failed/)
  assert.equal(runtime.generations.size, 0)
  assert.equal(messages.at(-1).value.type, 'cancel-generate')
})

test('synchronous audio delivery does not inspect asynchronous return values', async () => {
  const { runtime, messages } = runtimeWithWorker()
  const result = runtime.generate('Hello', {
    onChunkSync() {
      return { then() { throw new Error('async return value was inspected') } }
    },
  })
  const requestId = messages[0].value.requestId

  runtime.onMessage({ type: 'audio', requestId, samples: new Float32Array([0.25]) })
  await Promise.resolve()

  assert.equal(runtime.generations.has(requestId), true)
  runtime.onMessage({ type: 'generate-complete', requestId })
  await result
  assert.notEqual(messages.at(-1).value.type, 'cancel-generate')
})

test('aborting generation cancels the worker and rejects with AbortError', async () => {
  const { runtime, messages } = runtimeWithWorker()
  const controller = new AbortController()
  const result = runtime.generate('Hello', { signal: controller.signal })
  controller.abort()
  await assert.rejects(result, (error) => error.name === 'AbortError')
  assert.equal(messages.at(-1).value.type, 'cancel-generate')
  assert.equal(runtime.generations.size, 0)
})

test('an already-aborted load never starts the speech worker', async () => {
  const runtime = new SpeechWorkerRuntime()
  const controller = new AbortController()
  let workerStarted = false
  runtime.ensureWorker = () => { workerStarted = true }
  controller.abort()

  await assert.rejects(
    runtime.load({ signal: controller.signal }),
    (error) => error.name === 'AbortError',
  )
  assert.equal(workerStarted, false)
})

test('worker errors reject pending generation and release its lifecycle state', async () => {
  const { runtime, messages } = runtimeWithWorker()
  const result = runtime.generate('Hello')
  const requestId = messages[0].value.requestId
  runtime.onMessage({
    type: 'generate-error', requestId,
    error: { name: 'RangeError', message: 'model failed' },
  })
  await assert.rejects(result, (error) => (
    error.name === 'RangeError' && error.message === 'model failed'
  ))
  assert.equal(runtime.generations.size, 0)
})

test('a stopped worker is retired so the next attempt starts a fresh worker', async (t) => {
  const OriginalWorker = globalThis.Worker
  const workers = []
  globalThis.Worker = class FakeWorker {
    constructor() { this.terminated = false; workers.push(this) }
    postMessage() {}
    terminate() { this.terminated = true }
  }
  t.after(() => { globalThis.Worker = OriginalWorker })

  const runtime = new SpeechWorkerRuntime()
  t.after(() => runtime.dispose())
  const first = runtime.ensureWorker(SPEECH_RUNTIME)
  const pending = runtime.generate('Hello')
  first.onerror({ message: 'the speech worker crashed' })

  await assert.rejects(pending, /the speech worker crashed/)
  assert.equal(first.terminated, true)
  assert.equal(runtime.worker, null)
  const second = runtime.ensureWorker(SPEECH_RUNTIME)
  assert.notEqual(second, first)
  assert.equal(workers.length, 2)
})

test('an unwinding generation cannot release the successor that replaced it', () => {
  const ownership = new SpeechGenerationOwnership()
  ownership.claim('request-a')
  ownership.cancel()
  ownership.claim('request-b')

  assert.equal(ownership.release('request-a'), false)
  assert.equal(ownership.owns('request-b'), true)
  assert.equal(ownership.release('request-b'), true)
  assert.equal(ownership.owns('request-b'), false)
})
