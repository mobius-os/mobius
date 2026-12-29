import { test } from 'node:test'
import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'

import { copiedVoices, MAX_COPIED_VOICES, saveCopiedVoice } from '../speech/copiedVoices.js'
import {
  DEFAULT_SPEECH_MODEL_ID, speechEngines, speechModel, speechModelLoadSnapshot, speechModelPackages, speechModels,
  VOICE_COPYING_PACKAGES,
} from '../speech/speechModels.js'
import {
  copyVoice, removeSpeechModel, speechModelCatalog, speechPlaybackCatalog, streamSpeechModel,
} from '../speech/speechModelStore.js'
import { voicePrompt } from '../speech/voiceCopy/voicePrompt.js'
import { copiedVoiceBytes, copiedVoiceFile, readVoicePrint, writeVoicePrint } from '../speech/voiceCopy/voicePrint.js'

const ACTIVE_MODEL_KEY = 'mobius:speech:active-model:v1'
const FRAMES = 40
const PRINT = Float32Array.from({ length: FRAMES * 32 }, (_, index) => (index % 7) - 3)
const VOICE = { id: 'copied-voice-1', name: 'Hana', print: writeVoicePrint(PRINT) }
const DECLARATION = { limits: { max_bytes: 2 ** 30, max_asset_bytes: 2 ** 28, max_chunk_bytes: 2 ** 23 } }

function memoryStorage(initial = {}) {
  const values = new Map(Object.entries(initial))
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  }
}

// A device cache holding `packages`, whose chunks are the right size and empty.
function deviceHolding(packages) {
  const chunks = new Map(packages.flatMap((pkg) => pkg.assets.flatMap((asset) => (
    asset.chunks.map((chunk, index) => [`${pkg.key}/${asset.id}/${index}`, chunk])
  ))))
  const chunkName = (value) => {
    const path = new URL(typeof value === 'string' ? value : value.url).pathname.split('/').map(decodeURIComponent)
    return `${path.at(-4)}/${path.at(-2)}/${path.at(-1)}`
  }
  // A package's version is part of its address, so remember each as it is asked for.
  const urls = new Map()
  const cache = {
    async keys() {
      const held = [...chunks.keys()].map((name) => (
        urls.get(name) || `https://mobius.test/.mobius/device-assets/speech-v2/${name.replace('/', '/v/')}`
      ))
      const complete = new Set(held.map((url) => url.split('/').slice(0, -2).concat('.complete').join('/')))
      return [...held, ...complete].map((url) => ({ url }))
    },
    async put() {},
    async match(value) {
      const name = chunkName(value)
      const chunk = chunks.get(name)
      if (chunk) urls.set(name, typeof value === 'string' ? value : value.url)
      return chunk && new Response(new Uint8Array(chunk.bytes), {
        headers: { 'Content-Length': String(chunk.bytes), 'X-Mobius-SHA256': chunk.sha256 },
      })
    },
    async delete(value) { return chunks.delete(chunkName(value)) },
  }
  return {
    chunks,
    dependencies: {
      cacheStorage: {
        async keys() { return ['mobius-device-assets-v1-speech-v2'] },
        async open() { return cache },
      },
      cryptoImpl: webcrypto,
      origin: 'https://mobius.test',
      storageManager: {},
    },
  }
}

test('a copied person speaks every language, beside the built-in voices', async () => {
  const storage = memoryStorage()
  saveCopiedVoice(VOICE, storage)
  const copies = speechModels(storage).filter((model) => model.copy)
  assert.deepEqual(copies.map((model) => model.language), speechEngines().map((engine) => engine.languages[0]))
  const [english] = speechEngines()
  const { dependencies } = deviceHolding([english.package, VOICE_COPYING_PACKAGES.prompts])
  storage.setItem(ACTIVE_MODEL_KEY, 'pocket-tts-english-copy-copied-voice-1')
  const catalog = await speechModelCatalog({ storage, dependencies })
  const listed = catalog.models.filter((model) => model.cloned)
  assert.ok(listed.every((model) => model.copyId === VOICE.id && model.voice === 'Hana'))
  assert.deepEqual(listed.map((model) => model.state), ['ready', ...Array(speechEngines().length - 1).fill('partial')])
  assert.equal(catalog.copying.state, 'partial', 'recording another voice still needs the encoder')
  const playback = await speechPlaybackCatalog({ storage, dependencies })
  assert.equal(playback.activeModel.name, 'Hana')
})

test('a copied voice is streamed as the voice file its language reads', async () => {
  const storage = memoryStorage()
  saveCopiedVoice(VOICE, storage)
  const snapshot = speechModelLoadSnapshot('pocket-tts-german-copy-copied-voice-1', storage)
  const { dependencies } = deviceHolding(snapshot.packages)
  const received = {}
  const percents = []
  await streamSpeechModel(snapshot, {
    dependencies,
    onProgress: (percent) => percents.push(percent),
    onChunk: ({ assetId, offset, bytes }) => {
      assert.equal(offset, received[assetId] || 0)
      received[assetId] = offset + bytes.byteLength
    },
  })
  assert.deepEqual(received, snapshot.assetBytes)
  assert.deepEqual(Object.keys(received).sort(), ['config', 'model', 'tokenizer', 'voice'])
  assert.equal(percents.at(-1), 96)
})

test('a print becomes the prompt its language projects it to', () => {
  // Language 1's first row is all ones, and its projection copies a print's
  // first two numbers to outputs 0 and 1, the second one halved.
  const halves = new Uint16Array(2 * 33 * 1_024)
  const row = (index) => halves.subarray((33 + index) * 1_024, (34 + index) * 1_024)
  row(0).fill(0x3c00)
  row(1)[0] = 0x3c00
  row(2)[1] = 0x3800
  const file = copiedVoiceFile(PRINT, new Uint8Array(halves.buffer), 1)
  assert.equal(file.byteLength, copiedVoiceBytes(FRAMES))
  const start = 8 + Number(new DataView(file.buffer).getBigUint64(0, true))
  const { emb } = JSON.parse(new TextDecoder().decode(file.subarray(8, start)))
  assert.deepEqual([emb.dtype, emb.shape, emb.data_offsets], ['F32', [FRAMES + 1, 1_024], [0, file.byteLength - start]])
  const prompt = new Float32Array(file.buffer, start)
  assert.ok(prompt.subarray(0, 1_024).every((value) => value === 1))
  assert.deepEqual([...prompt.subarray(3 * 1_024, 3 * 1_024 + 3)], [PRINT[64], PRINT[65] / 2, 0])
})

test('copying a recording keeps its print here and gives it back for other devices', async () => {
  const storage = memoryStorage()
  const { dependencies } = deviceHolding(Object.values(VOICE_COPYING_PACKAGES))
  assert.equal((await speechModelCatalog({ storage, dependencies })).copying.state, 'ready')
  const stages = new Set()
  const samples = new Float32Array(72_000)
  const copied = await copyVoice({ ...VOICE, samples }, {
    appId: 1,
    declaration: DECLARATION,
    storage,
    dependencies,
    onProgress: ({ stage }) => stages.add(stage),
    makePrint: async ({ encoder, samples: prompt, onProgress }) => {
      assert.equal(encoder.byteLength, VOICE_COPYING_PACKAGES.encoder.assets[0].bytes)
      assert.deepEqual(prompt, voicePrompt(samples))
      onProgress(50)
      return PRINT
    },
  })
  assert.deepEqual(copied, VOICE)
  assert.deepEqual(readVoicePrint(copied.print), PRINT)
  assert.deepEqual(copiedVoices(storage).map((voice) => voice.name), ['Hana'])
  assert.ok(stages.has('copying'))
})

test('a first copy that fails leaves no downloads behind, and an impossible one fetches none', async () => {
  const storage = memoryStorage()
  const device = deviceHolding(Object.values(VOICE_COPYING_PACKAGES))
  const failing = (value) => copyVoice({ ...VOICE, samples: new Float32Array(72_000), ...value }, {
    appId: 1, declaration: DECLARATION, storage, dependencies: device.dependencies,
    makePrint: async () => { throw new Error('out of memory') },
  })
  await assert.rejects(failing({ id: '../x' }), { code: 'invalid_request' })
  await assert.rejects(failing({ samples: new Float32Array(10) }), /could not be used/)
  assert.ok(device.chunks.size > 0, 'neither touched the downloads')
  saveCopiedVoice({ ...VOICE, id: 'copied-voice-2' }, storage)
  await assert.rejects(failing(), /out of memory/)
  assert.ok(device.chunks.size > 0, 'another copied voice still uses them')
  storage.removeItem('mobius:speech:copied-voices:v1')
  await assert.rejects(failing(), /out of memory/)
  assert.equal(device.chunks.size, 0)
})

test('removing a copied voice removes it from every language, and the last one its downloads', async () => {
  const storage = memoryStorage()
  saveCopiedVoice(VOICE, storage)
  saveCopiedVoice({ ...VOICE, id: 'copied-voice-2', name: 'Second' }, storage)
  storage.setItem(ACTIVE_MODEL_KEY, 'pocket-tts-german-copy-copied-voice-1')
  const george = speechModelPackages(speechModel(DEFAULT_SPEECH_MODEL_ID))
  const device = deviceHolding([...george, ...Object.values(VOICE_COPYING_PACKAGES)])
  const options = { storage, dependencies: device.dependencies, appId: 1, declaration: DECLARATION }
  const holdsCopying = () => [...device.chunks.keys()].some((name) => /voice-(encoder|prompts)/.test(name))

  await removeSpeechModel('pocket-tts-italian-copy-copied-voice-1', options)
  assert.equal(storage.getItem(ACTIVE_MODEL_KEY), null)
  assert.deepEqual(copiedVoices(storage).map((voice) => voice.id), ['copied-voice-2'])
  assert.ok(holdsCopying())

  await removeSpeechModel('pocket-tts-english-copy-copied-voice-2', options)
  assert.equal(holdsCopying(), false)
  assert.equal((await speechModelCatalog(options)).activeModelId, DEFAULT_SPEECH_MODEL_ID)
})

test('a device keeps only prints it can speak with, up to a limit', () => {
  const storage = memoryStorage()
  for (const broken of [
    { ...VOICE, print: 'AAAA' },
    { ...VOICE, print: '*' },
    { ...VOICE, print: writeVoicePrint(Float32Array.from(PRINT, () => Number.NaN)) },
    { ...VOICE, id: '../x' },
  ]) assert.throws(() => saveCopiedVoice(broken, storage), { code: 'invalid_request' })
  for (let index = 0; index < MAX_COPIED_VOICES; index += 1) {
    saveCopiedVoice({ ...VOICE, id: `copied-voice-${index}` }, storage)
  }
  assert.throws(() => saveCopiedVoice({ ...VOICE, id: 'one-too-many' }, storage), { code: 'limit' })
  saveCopiedVoice({ ...VOICE, name: 'Renamed' }, storage)
  assert.equal(copiedVoices(storage).length, MAX_COPIED_VOICES)
  assert.deepEqual(copiedVoices(memoryStorage({ 'mobius:speech:copied-voices:v1': '{"not":"a list"}' })), [])
})
