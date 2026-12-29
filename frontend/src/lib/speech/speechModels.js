import { POCKET_TTS_ASSETS } from './speechModelAssets.js'
import { copiedVoices } from './copiedVoices.js'
import { SPEECH_RUNTIME } from './speechWorkerAsset.js'

// English first: Voice apps list languages in this order.
const LANGUAGES = Object.freeze({
  english: 'English',
  dutch: 'Dutch',
  french: 'French',
  german: 'German',
  italian: 'Italian',
  portuguese: 'Portuguese',
  spanish: 'Spanish',
})
// The same six people speak every language, so a reader keeps its voice when
// the language changes. Kyutai publishes more; these stayed most like
// themselves, and natural, in all of them.
const VOICES = Object.freeze({
  george: 'George', jane: 'Jane', michael: 'Michael', anna: 'Anna', paul: 'Paul', vera: 'Vera',
})
// Choices saved before every voice spoke every language, and the closest voice
// now. Any other retired choice becomes the default voice.
const RETIRED_CHOICES = Object.freeze({
  'phonon-harper': 'pocket-tts-english-jane',
  'phonon-hadley': 'pocket-tts-english-jane',
  'phonon-juniper': 'pocket-tts-english-jane',
  'phonon-everly': 'pocket-tts-english-jane',
  'phonon-miles': 'pocket-tts-english-michael',
  'phonon-trevor': 'pocket-tts-english-michael',
  'phonon-maeve': 'pocket-tts-english-anna',
  'phonon-hugh': 'pocket-tts-english-paul',
  'pocket-tts-alba': 'pocket-tts-english-anna',
  'pocket-tts-fantine': 'pocket-tts-english-anna',
  'pocket-tts-eponine': 'pocket-tts-english-anna',
  'pocket-tts-azelma': 'pocket-tts-english-jane',
  'pocket-tts-cosette': 'pocket-tts-english-jane',
  'pocket-tts-juergen': 'pocket-tts-german-george',
  'pocket-tts-giovanni': 'pocket-tts-italian-george',
  'pocket-tts-rafael': 'pocket-tts-portuguese-george',
  'pocket-tts-lola': 'pocket-tts-spanish-jane',
})
// Where a device once kept recordings to copy voices from, for models that are
// gone. Voice holds every one of them on the owner's Möbius, so the catalog
// clears this copy to give its space back.
export const RETIRED_CLONED_PROFILES_KEY = 'mobius:speech:cloned-profiles:v1'

function asset(file, id) {
  const value = POCKET_TTS_ASSETS[file]
  if (!value) throw new Error(`Missing speech asset: ${file}`)
  return Object.freeze({ id, ...value })
}

function enginePackage(languageId) {
  return Object.freeze({
    // The key names one exact download on every device. New files need a new
    // key; the catalog then frees the old download (speechModelStore.js).
    key: `pocket-tts-2026-10-${languageId}-q5-engine-v1`,
    assets: Object.freeze([
      asset(`${languageId}-tokenizer.json`, 'tokenizer'),
      asset(`${languageId}-config.json`, 'config'),
      asset(`${languageId}-q5.packed`, 'model'),
    ]),
  })
}

function profilePackage(languageId, voiceId) {
  return Object.freeze({
    key: `pocket-tts-2026-10-${languageId}-${voiceId}-profile-v1`,
    assets: Object.freeze([asset(`${languageId}-${voiceId}.packed`, 'voice')]),
  })
}

// What copying a voice needs on top of a language. `encoder` turns a recording
// into a voice print and is only needed to record; `prompts` lets each language
// speak from one, in the order of LANGUAGES (voiceCopy/voicePrint.js).
export const VOICE_COPYING_PACKAGES = Object.freeze({
  encoder: Object.freeze({
    key: 'pocket-tts-2026-10-voice-encoder-v1',
    assets: Object.freeze([asset('voice-encoder.packed', 'encoder')]),
  }),
  prompts: Object.freeze({
    key: 'pocket-tts-2026-10-voice-prompts-v1',
    assets: Object.freeze([asset('voice-prompts.bin', 'prompts')]),
  }),
})

export const SPEECH_MODEL_PARTITION = 'speech-v2'
// The shell picks every speech-model URL, so this host is shell-owned
// rather than reviewed per app. The relay separately accepts only the exact
// catalog files (`_SPEECH_CATALOG`) and never reads this list.
export const SPEECH_MODEL_ORIGINS = Object.freeze(['https://github.com'])
export const SPEECH_MODEL_STORAGE_LIMITS = Object.freeze({
  max_bytes: 768 * 1024 * 1024,
  max_asset_bytes: 256 * 1024 * 1024,
  max_chunk_bytes: 8 * 1024 * 1024,
})

function packageBytes(pkg) {
  return pkg.assets.reduce((total, item) => total + item.bytes, 0)
}

const engines = Object.freeze(Object.entries(LANGUAGES).map(([languageId, language]) => {
  const pkg = enginePackage(languageId)
  return Object.freeze({
    id: `pocket-tts-${languageId}`,
    name: `Pocket TTS · ${language}`,
    delivery: 'device',
    languageId,
    languages: Object.freeze([language]),
    storedBytes: packageBytes(pkg),
    package: pkg,
  })
}))

function voiceModel(engine, { id, voice, description, profile, ...rest }) {
  const profileBytes = packageBytes(profile)
  return Object.freeze({
    id: `${engine.id}-${id}`,
    name: voice,
    engineId: engine.id,
    engine: 'Pocket TTS · Q5',
    voice,
    language: engine.languages[0],
    description,
    sampleRate: 24_000,
    temperature: 0.3,
    sharedBytes: engine.storedBytes,
    profileBytes,
    storedBytes: engine.storedBytes + profileBytes,
    packages: Object.freeze([engine.package, profile]),
    ...rest,
  })
}

const builtInModels = Object.freeze(engines.flatMap((engine) => (
  Object.entries(VOICES).map(([voiceId, voice]) => voiceModel(engine, {
    id: voiceId,
    voice,
    description: `Private, on-device ${engine.languages[0]} voice.`,
    profile: profilePackage(engine.languageId, voiceId),
  }))
)))

// A copied person speaks every language too, from one recording.
function copiedModels(storage) {
  return copiedVoices(storage).flatMap((copy) => engines.map((engine, index) => voiceModel(engine, {
    id: `copy-${copy.id}`,
    voice: copy.name,
    description: `Copied from a recording, speaking ${engine.languages[0]} on this device.`,
    profile: VOICE_COPYING_PACKAGES.prompts,
    copy,
    promptIndex: index,
  })))
}

export const DEFAULT_SPEECH_ENGINE_ID = 'pocket-tts-english'
export const DEFAULT_SPEECH_MODEL_ID = 'pocket-tts-english-george'

/** The voice that now stands for a saved choice this Möbius no longer has. */
export function replacementSpeechModel(modelId) {
  return speechModel(RETIRED_CHOICES[modelId] || DEFAULT_SPEECH_MODEL_ID)
}

export function speechEngines() { return engines }
export function speechEngine(engineId) { return engines.find((engine) => engine.id === engineId) || null }

/** Every voice this device can offer: the built-in ones, then its copied ones. */
export function speechModels(storage) {
  return [...builtInModels, ...copiedModels(storage)]
}
export function speechModel(modelId, storage) {
  return speechModels(storage).find((model) => model.id === modelId) || null
}
/** Every download a device may still need; anything else it holds is retired. */
export function speechPackageKeys() {
  return new Set([
    ...engines.map((engine) => engine.package),
    ...builtInModels.flatMap((model) => model.packages),
    ...Object.values(VOICE_COPYING_PACKAGES),
  ].map((pkg) => pkg.key))
}
export function speechModelPackages(model) { return model?.packages || [] }

// What the engine is sent. A copied voice's file is made here from its print and
// the language's prompt, so its size is known before that download is read.
function modelAssetBytes(model) {
  const [engine, profile] = model.packages
  return Object.fromEntries([
    ...engine.assets.map((item) => [item.id, item.bytes]),
    ['voice', model.copy ? model.copy.voiceBytes : packageBytes(profile)],
  ])
}

// Voice before 1.20 asks for a bare language engine (`engineId`) to speak a
// recording. Refuse that plainly rather than stream a voice it did not ask for.
export function recordingUnsupported() {
  const error = new Error('Update Voice to hear your copied voices.')
  error.code = 'unsupported'
  error.name = 'NotSupportedError'
  return error
}

export function speechModelLoadSnapshot(modelId, storage) {
  const model = speechModel(modelId, storage)
  if (!model) return null
  const assetBytes = modelAssetBytes(model)
  return Object.freeze({
    modelId: model.id,
    runtime: SPEECH_RUNTIME,
    identity: model.id,
    assetBytes,
    temperature: model.temperature || 0.3,
    packages: model.packages,
    copy: model.copy || null,
    promptIndex: model.promptIndex,
    streamedBytes: Object.values(assetBytes).reduce((total, bytes) => total + bytes, 0),
  })
}

export function publicSpeechModel(model) {
  return model ? {
    id: model.id, name: model.name, engineId: model.engineId, engine: model.engine,
    voice: model.voice, language: model.language, description: model.description,
    sampleRate: model.sampleRate, sharedBytes: model.sharedBytes,
    profileBytes: model.profileBytes, storedBytes: model.storedBytes,
    // The same id in every language that copied voice speaks.
    cloned: Boolean(model.copy), copyId: model.copy?.id || '',
  } : null
}

export function publicSpeechEngine(engine) {
  return engine ? {
    id: engine.id, name: engine.name, delivery: engine.delivery,
    // Voice before 1.20 reads this to offer a recording that belongs to one
    // language. A copied voice speaks them all; the catalog's `copying` says so.
    languages: [...engine.languages], storedBytes: engine.storedBytes, cloning: false,
  } : null
}
