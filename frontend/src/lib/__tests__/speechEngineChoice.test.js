import { test } from 'node:test'
import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'

import {
  DEFAULT_SPEECH_ENGINE_ID,
  DEFAULT_SPEECH_MODEL_ID,
  speechEngine,
  speechEngines,
  speechModel,
  speechModelPackages,
  speechModels,
  speechPackageKeys,
  SPEECH_MODEL_STORAGE_LIMITS,
} from '../speech/speechModels.js'
import { POCKET_TTS_ASSETS } from '../speech/speechModelAssets.js'
import { speechModelCatalog, speechPlaybackCatalog } from '../speech/speechModelStore.js'
import { openSpeechModelsCapability } from '../speech/speechModelsProviderRuntime.js'
import { openSpeechCapability } from '../speech/speechProviderRuntime.js'
import { phononWasmUrl, SPEECH_RUNTIME, speechRuntime } from '../speech/speechWorkerAsset.js'
import * as phononRuntime from '../speech/phononTtsRuntime.js'

const ACTIVE_MODEL_KEY = 'mobius:speech:active-model:v1'
const CLONED_PROFILES_KEY = 'mobius:speech:cloned-profiles:v1'

function memoryStorage(initial = {}) {
  const values = new Map(Object.entries(initial))
  return {
    getItem(key) { return values.get(key) ?? null },
    setItem(key, value) { values.set(key, value) },
    removeItem(key) { values.delete(key) },
  }
}

// A device cache that holds exactly these packages, verified.
function deviceHolding(packages) {
  const chunks = new Map()
  for (const pkg of packages) {
    for (const asset of pkg.assets) {
      asset.chunks.forEach((chunk, index) => chunks.set(`${pkg.key}/${asset.id}/${index}`, chunk))
    }
  }
  const cache = {
    async match(value) {
      const path = new URL(typeof value === 'string' ? value : value.url).pathname
        .split('/').map(decodeURIComponent)
      const chunk = chunks.get(`${path.at(-4)}/${path.at(-2)}/${path.at(-1)}`)
      if (!chunk) return undefined
      return new Response('', {
        headers: { 'Content-Length': String(chunk.bytes), 'X-Mobius-SHA256': chunk.sha256 },
      })
    },
    async delete() { throw new Error('valid cached chunks must not be deleted') },
  }
  return {
    cacheStorage: {
      async keys() { return packages.length ? ['mobius-device-assets-v1-speech-v2'] : [] },
      async open() { return cache },
    },
    cryptoImpl: webcrypto,
    origin: 'https://mobius.test',
    storageManager: {},
  }
}

test('new devices default to George in English, the only English download', () => {
  assert.equal(DEFAULT_SPEECH_MODEL_ID, 'pocket-tts-english-george')
  assert.equal(speechModel(DEFAULT_SPEECH_MODEL_ID).engineId, DEFAULT_SPEECH_ENGINE_ID)
  assert.deepEqual(
    speechEngines().filter((engine) => engine.languages.includes('English')).map((engine) => engine.id),
    [DEFAULT_SPEECH_ENGINE_ID],
  )
})

test('the same people speak every language', () => {
  const people = speechEngines().map((engine) => (
    speechModels().filter((model) => model.engineId === engine.id).map((model) => model.voice)
  ))
  assert.equal(people.length, 7)
  for (const voices of people) assert.deepEqual(voices, ['George', 'Jane', 'Michael', 'Anna', 'Paul', 'Vera'])
})

test('the smaller language files replace the old downloads under new keys', () => {
  const keys = speechPackageKeys()
  for (const id of ['german', 'italian', 'portuguese', 'spanish']) {
    // A changed file under an unchanged key would mix old and new pieces.
    assert.equal(keys.has(`pocket-tts-v2-${id}-q8-cloning-engine-v1`), false)
    assert.equal(keys.has(`pocket-tts-2026-10-${id}-q5-engine-v1`), true)
  }
})

test('a retired voice becomes its closest replacement, in the same language', async () => {
  const waiting = (saved) => speechModelCatalog({
    storage: memoryStorage({ [ACTIVE_MODEL_KEY]: saved }), dependencies: deviceHolding([]),
  })
  for (const [saved, now] of [
    ['phonon-easton', 'pocket-tts-english-george'],
    ['phonon-maeve', 'pocket-tts-english-anna'],
    ['phonon-juniper', 'pocket-tts-english-jane'],
    ['pocket-tts-alba', 'pocket-tts-english-anna'],
    ['pocket-tts-marius', 'pocket-tts-english-george'],
    ['pocket-tts-juergen', 'pocket-tts-german-george'],
    ['pocket-tts-lola', 'pocket-tts-spanish-jane'],
  ]) assert.equal((await waiting(saved)).activeModelId, now, saved)
})

test('a device waits for its replacement voice rather than read in another language', async () => {
  const storage = memoryStorage({ [ACTIVE_MODEL_KEY]: 'phonon-easton' })
  const german = speechModelPackages(speechModel('pocket-tts-german-george'))
  assert.equal((await speechPlaybackCatalog({ storage, dependencies: deviceHolding(german) })).activeModel, null)

  const jane = speechModel('pocket-tts-english-jane')
  const catalog = await speechModelCatalog({
    storage, dependencies: deviceHolding([...german, ...speechModelPackages(jane)]),
  })
  assert.equal(catalog.activeModelId, jane.id, 'another English voice already here reads meanwhile')
})

test('a chosen voice in another language stays chosen', async () => {
  const pocket = speechModel('pocket-tts-german-george')
  const options = {
    storage: memoryStorage({ [ACTIVE_MODEL_KEY]: pocket.id }),
    dependencies: deviceHolding(speechModelPackages(pocket)),
  }
  assert.equal((await speechModelCatalog(options)).activeModelId, pocket.id)
  assert.equal((await speechPlaybackCatalog(options)).activeModel.id, pocket.id)
})

test('a device that chose a recorded voice in any language moves to the default voice', async () => {
  const german = speechModelPackages(speechModel('pocket-tts-german-george'))
  const george = speechModelPackages(speechModel(DEFAULT_SPEECH_MODEL_ID))
  for (const clone of ['pocket-tts-clone-english', 'pocket-tts-clone-german']) {
    const storage = memoryStorage({ [ACTIVE_MODEL_KEY]: clone })
    const waiting = { storage, dependencies: deviceHolding(german) }
    assert.equal((await speechModelCatalog(waiting)).activeModelId, DEFAULT_SPEECH_MODEL_ID, clone)
    assert.equal((await speechPlaybackCatalog(waiting)).activeModel, null, clone)
    const ready = { storage, dependencies: deviceHolding([...german, ...george]) }
    assert.equal((await speechPlaybackCatalog(ready)).activeModel.id, DEFAULT_SPEECH_MODEL_ID, clone)
  }
})

test('the catalog forgets the recordings this device once copied voices from', async () => {
  const storage = memoryStorage({
    [CLONED_PROFILES_KEY]: JSON.stringify([{ languageId: 'english', name: 'Mine', pcm16Base64: 'AAAA' }]),
  })
  const catalog = await speechModelCatalog({ storage, dependencies: deviceHolding([]) })
  assert.equal(storage.getItem(CLONED_PROFILES_KEY), null)
  assert.ok(catalog.models.every((model) => model.cloned === false))
})

test('an older Voice asking to speak a recording is refused politely', async () => {
  const german = speechEngine('pocket-tts-german')
  await assert.rejects(
    streamManifest(openSpeechModelsCapability, { operation: 'read', engineId: german.id }, [german.package]),
    { code: 'unsupported', message: /Update Voice/ },
  )
  await assert.rejects(
    streamManifest(openSpeechCapability, { operation: 'model-stream', engineId: german.id }, [german.package]),
    { code: 'unsupported' },
  )
  await assert.rejects(
    streamManifest(openSpeechModelsCapability, { operation: 'save-clone', language: 'German' }, []),
    { code: 'unsupported' },
  )
})

test('reading the catalog frees retired downloads and keeps every listed one', async () => {
  const root = 'https://mobius.test/.mobius/device-assets/speech-v2/'
  const kept = [...speechPackageKeys()].map((key) => `${root}${key}/v/model/0`)
  const entries = new Set([
    `${root}pocket-tts-v2-english-marius-profile-v1/v/voice/0`,
    `${root}pocket-tts-v2-german-q8-cloning-engine-v1/v/model/0`,
    `${root}phonon-31m-en-q8-engine-v1/v/model/0`,
    `${root}phonon-31m-en-easton-profile-v1/v/voice/0`,
    ...kept,
  ])
  await speechModelCatalog({
    storage: memoryStorage(),
    dependencies: {
      cacheStorage: {
        async keys() { return ['mobius-device-assets-v1-speech-v2'] },
        async open() {
          return {
            async keys() { return [...entries].map((url) => ({ url })) },
            async match() { return undefined },
            async delete({ url }) { return entries.delete(url) },
          }
        },
      },
      cryptoImpl: webcrypto, origin: 'https://mobius.test', storageManager: {},
    },
  })
  assert.deepEqual([...entries], kept)
})

test('a fresh device with nothing downloaded offers the default voice', async () => {
  const catalog = await speechModelCatalog({ storage: memoryStorage(), dependencies: deviceHolding([]) })
  assert.equal(catalog.activeModelId, DEFAULT_SPEECH_MODEL_ID)
  const english = catalog.models.filter((model) => model.language === 'English')
  assert.ok(english.every((model) => model.engineId === DEFAULT_SPEECH_ENGINE_ID))
  // An older Voice app reads `cloning` to decide whether to offer recording.
  assert.ok(catalog.engines.every((engine) => engine.cloning === false))
})

function streamManifest(open, input, packages, storage = memoryStorage()) {
  return new Promise((resolve, reject) => {
    let control
    control = open({
      appId: 61,
      input,
      declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
      storage,
      dependencies: deviceHolding(packages),
      channel: {
        ready() {},
        event(name, value) {
          if (name !== 'manifest') return
          resolve(value)
          control.control('cancel')
        },
        result() {},
        error(error) { if (error?.name !== 'AbortError') reject(error) },
      },
    })
  })
}

test('every language streams the same engine and the four files it reads', async () => {
  for (const [open, operation, id] of [
    [openSpeechModelsCapability, 'read', DEFAULT_SPEECH_MODEL_ID],
    [openSpeechCapability, 'model-stream', 'pocket-tts-german-george'],
  ]) {
    const manifest = await streamManifest(open, { operation, modelId: id }, speechModelPackages(speechModel(id)))
    assert.deepEqual(manifest.runtime, {
      id: 'phonon', worker: '/speech/phonon-tts-worker.js', wasm: '/speech/phonon-tts-simd.wasm',
    })
    assert.deepEqual(Object.keys(manifest.assetBytes).sort(), ['config', 'model', 'tokenizer', 'voice'])
    assert.equal('clonedVoiceSamples' in manifest, false)
  }
})

test('an app that names no voice streams the one chosen in the Voice app', async () => {
  for (const id of [DEFAULT_SPEECH_MODEL_ID, 'pocket-tts-german-george']) {
    const manifest = await streamManifest(
      openSpeechCapability, { operation: 'model-stream' }, speechModelPackages(speechModel(id)),
      memoryStorage({ [ACTIVE_MODEL_KEY]: id }),
    )
    assert.equal(manifest.modelId, id)
  }
  await assert.rejects(
    streamManifest(openSpeechCapability, { operation: 'model-stream' }, []),
    { code: 'not_installed' },
  )
})

test('a manifest naming any other engine, or none, is refused', () => {
  assert.equal(speechRuntime('phonon'), SPEECH_RUNTIME)
  for (const id of [undefined, 'pocket-tts', 'kokoro', 'toString']) {
    assert.throws(() => speechRuntime(id), /newer version of Möbius/)
  }
})

test('every voice download is verified chunk by chunk, and none is non-commercial', () => {
  const assets = Object.entries(POCKET_TTS_ASSETS)
  assert.equal(assets.length, 7 * (3 + 6) + 2)
  for (const [file, asset] of assets) {
    assert.equal(asset.chunks.reduce((total, chunk) => total + chunk.bytes, 0), asset.bytes, file)
    for (const chunk of asset.chunks) {
      assert.ok(chunk.bytes <= SPEECH_MODEL_STORAGE_LIMITS.max_chunk_bytes)
      assert.match(chunk.sha256, /^[0-9a-f]{64}$/)
    }
    // Kyutai's Cosette and Jean, and Gradium's Phonon models, are not licensed for this.
    assert.doesNotMatch(asset.url, /cosette|jean|phonon|gradium/)
  }
})

test('the vendored Phonon runtime exposes the streaming model allocation it was adapted for', () => {
  assert.equal(typeof phononRuntime.default, 'function')
  assert.equal(typeof phononRuntime.allocate_model_weights, 'function')
  assert.equal(typeof phononRuntime.model_load_from_allocated_weights, 'function')
  assert.equal(typeof phononRuntime.free_allocated_model_weights, 'function')
})

test('Phonon loads its Relaxed SIMD build only where the browser can compile it', () => {
  const simd = 'https://mobius.test/speech/phonon-tts-simd.wasm'
  assert.equal(phononWasmUrl(simd, true), 'https://mobius.test/speech/phonon-tts-relaxed.wasm')
  assert.equal(phononWasmUrl(simd, false), simd)
})
