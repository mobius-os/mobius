import { PHONON_ASSETS } from './phononModelAssets.js'
import { POCKET_TTS_V2_ASSETS } from './speechModelAssets.js'

// Two engines share this catalogue. Phonon reads English: its download is less
// than half the size of Pocket TTS's and it starts speaking several times
// sooner. Pocket TTS reads the other languages, because Phonon's models for
// them may not be used commercially, and it makes every cloned voice, because
// Phonon can only clone through its maker's online service.
const LANGUAGE_SPECS = Object.freeze([
  Object.freeze({ id: 'english', label: 'English' }),
  Object.freeze({ id: 'german', label: 'German', voice: 'juergen', voiceLabel: 'Jürgen' }),
  Object.freeze({ id: 'italian', label: 'Italian', voice: 'giovanni', voiceLabel: 'Giovanni' }),
  Object.freeze({ id: 'portuguese', label: 'Portuguese', voice: 'rafael', voiceLabel: 'Rafael' }),
  Object.freeze({ id: 'spanish', label: 'Spanish', voice: 'lola', voiceLabel: 'Lola' }),
])

const PHONON_VOICES = Object.freeze([
  ['harper', 'Harper'], ['hadley', 'Hadley'], ['juniper', 'Juniper'], ['everly', 'Everly'],
  ['miles', 'Miles'], ['trevor', 'Trevor'], ['maeve', 'Maeve'], ['hugh', 'Hugh'],
])

// The English voices Phonon replaced. A device that already downloaded one
// keeps it until its owner removes it; nobody is offered it any more.
const RETIRED_ENGLISH_VOICES = Object.freeze([
  ['alba', 'Alba'], ['azelma', 'Azelma'], ['cosette', 'Cosette'], ['eponine', 'Eponine'],
  ['fantine', 'Fantine'], ['javert', 'Javert'], ['jean', 'Jean'], ['marius', 'Marius'],
])
const CLONED_PROFILES_KEY = 'mobius:speech:cloned-profiles:v1'
const MIN_CLONE_PCM_BYTES = 24_000 * 3 * 2
const MAX_CLONE_PCM_BYTES = 24_000 * 8 * 2
const MIN_CLONE_SIGNAL_RMS = 0.001
const MIN_CLONE_SIGNAL_RANGE = 0.005

function asset(assets, file, id) {
  const value = assets[file]
  if (!value) throw new Error(`Missing speech asset: ${file}`)
  return Object.freeze({ id, ...value })
}

function enginePackage(language) {
  return Object.freeze({
    key: `pocket-tts-v2-${language.id}-q8-cloning-engine-v1`,
    assets: Object.freeze([
      asset(POCKET_TTS_V2_ASSETS, `${language.id}-tokenizer.model`, 'tokenizer'),
      asset(POCKET_TTS_V2_ASSETS, `${language.id}-q8.gguf`, 'model'),
    ]),
  })
}

function profilePackage(languageId, voiceId) {
  return Object.freeze({
    key: `pocket-tts-v2-${languageId}-${voiceId}-profile-v1`,
    assets: Object.freeze([asset(POCKET_TTS_V2_ASSETS, `${languageId}-${voiceId}.safetensors`, 'voice')]),
  })
}

export const SPEECH_MODEL_PARTITION = 'speech-v2'
// The shell picks every speech-model URL, so these hosts are shell-owned rather
// than reviewed per app. The relay separately accepts only the catalog's exact
// files (`_SPEECH_MODEL_URLS`, `_PHONON_URLS`) and never reads this list.
export const SPEECH_MODEL_ORIGINS = Object.freeze(['https://github.com', 'https://huggingface.co'])
export const SPEECH_MODEL_STORAGE_LIMITS = Object.freeze({
  // Room for every engine and voice at once. The Voice app declares the same
  // amount, which is what a download is checked against.
  max_bytes: 1024 * 1024 * 1024,
  max_asset_bytes: 256 * 1024 * 1024,
  max_chunk_bytes: 8 * 1024 * 1024,
})

const packageBytes = (pkg) => pkg.assets.reduce((total, item) => total + item.bytes, 0)

const pocketEngines = Object.freeze(LANGUAGE_SPECS.map((language) => {
  const pkg = enginePackage(language)
  return Object.freeze({
    id: `pocket-tts-xn-q8-${language.id}`,
    name: `Pocket TTS · ${language.label}`,
    delivery: 'device',
    languages: Object.freeze([language.label]),
    storedBytes: packageBytes(pkg),
    package: pkg,
  })
}))

const phononPackage = Object.freeze({
  key: 'phonon-31m-english-q8-engine-v1',
  assets: Object.freeze([
    asset(PHONON_ASSETS, 'tokenizer.json', 'tokenizer'),
    asset(PHONON_ASSETS, 'model.q8.gguf', 'model'),
    asset(PHONON_ASSETS, 'config.json', 'config'),
  ]),
})
const phononEngine = Object.freeze({
  id: 'phonon-31m-q8-english',
  name: 'Phonon · English',
  delivery: 'device',
  languages: Object.freeze(['English']),
  storedBytes: packageBytes(phononPackage),
  package: phononPackage,
})

// One engine per language reads the offered voices, and one per language
// clones. They are the same engine everywhere but in English.
const engines = Object.freeze([
  phononEngine,
  ...pocketEngines.filter((engine) => engine.languages[0] !== 'English'),
])
const allEngines = Object.freeze([phononEngine, ...pocketEngines])
const cloningEngineFor = (language) => pocketEngines.find((engine) => engine.languages[0] === language)

export const DEFAULT_SPEECH_ENGINE_ID = engines[0].id

function builtInModel({ id, label, language, engine, engineLabel, profile, retired = false }) {
  const profileBytes = packageBytes(profile)
  return Object.freeze({
    id,
    name: label,
    engineId: engine.id,
    engine: engineLabel,
    voice: label,
    language,
    description: `Private, on-device ${language} voice.`,
    sampleRate: 24_000,
    temperature: 0.3,
    sharedBytes: engine.storedBytes,
    profileBytes,
    storedBytes: engine.storedBytes + profileBytes,
    packages: Object.freeze([engine.package, profile]),
    retired,
  })
}

const phononModel = ([id, label]) => builtInModel({
  id: `phonon-${id}`,
  label,
  language: 'English',
  engine: phononEngine,
  engineLabel: 'Phonon 31M · Q8',
  profile: Object.freeze({
    key: `phonon-english-${id}-profile-v1`,
    assets: Object.freeze([asset(PHONON_ASSETS, `${id}.safetensors`, 'voice')]),
  }),
})

const pocketModel = (languageId, language, id, label, options) => builtInModel({
  id: `pocket-tts-${id}`,
  label,
  language,
  engine: cloningEngineFor(language),
  engineLabel: 'Pocket TTS v2 · Q8',
  profile: profilePackage(languageId, id),
  ...options,
})

const builtInModels = Object.freeze([
  ...PHONON_VOICES.map(phononModel),
  ...LANGUAGE_SPECS.filter((item) => item.id !== 'english')
    .map((item) => pocketModel(item.id, item.label, item.voice, item.voiceLabel)),
  ...RETIRED_ENGLISH_VOICES
    .map(([id, label]) => pocketModel('english', 'English', id, label, { retired: true })),
])

export const DEFAULT_SPEECH_MODEL_ID = builtInModels[0].id

/** The engine that reads each language's offered voices. */
export function speechEngines() { return engines }
/** The engine that clones a voice in each language. */
export function cloningSpeechEngines() { return pocketEngines }
export function speechEngine(engineId) { return allEngines.find((engine) => engine.id === engineId) || null }

function profileStorageError(message, cause, code = 'storage_corrupt') {
  const error = new Error(message, cause ? { cause } : undefined)
  error.code = code
  return error
}

function encodedPcmBytes(value) {
  if (typeof value !== 'string' || value.length % 4 !== 0
    || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(value)) {
    return 0
  }
  const padding = value.endsWith('==') ? 2 : (value.endsWith('=') ? 1 : 0)
  return value.length / 4 * 3 - padding
}

function normalizeClonedProfile(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)
    || !LANGUAGE_SPECS.some((language) => language.id === value.languageId)
    || (value.name !== undefined && typeof value.name !== 'string')) {
    return null
  }
  const pcmBytes = encodedPcmBytes(value.pcm16Base64)
  if (pcmBytes < MIN_CLONE_PCM_BYTES || pcmBytes > MAX_CLONE_PCM_BYTES || pcmBytes % 2 !== 0) {
    return null
  }
  const profile = {
    languageId: value.languageId,
    name: String(value.name || '').trim().slice(0, 40) || 'My voice',
    pcm16Base64: value.pcm16Base64,
  }
  return Object.freeze(profile)
}

function clonedProfileState(storage = globalThis.localStorage) {
  let raw
  try {
    raw = storage?.getItem?.(CLONED_PROFILES_KEY)
  } catch (error) {
    return {
      profiles: [],
      error: profileStorageError('The saved voice library is unavailable.', error, 'storage_unavailable'),
    }
  }
  if (raw == null || raw === '') return { profiles: [], error: null }
  let values
  try { values = JSON.parse(raw) } catch (error) {
    return { profiles: [], error: profileStorageError('The saved voice library is damaged.', error) }
  }
  if (!Array.isArray(values)) {
    return { profiles: [], error: profileStorageError('The saved voice library is damaged.') }
  }
  const profiles = []
  const languages = new Set()
  for (const value of values) {
    const profile = normalizeClonedProfile(value)
    if (!profile || languages.has(profile.languageId)) {
      return { profiles: [], error: profileStorageError('The saved voice library is damaged.') }
    }
    profiles.push(profile)
    languages.add(profile.languageId)
  }
  return { profiles, error: null }
}

function readClonedProfiles(storage = globalThis.localStorage) {
  return clonedProfileState(storage).profiles
}

export function clonedSpeechLibraryStatus(storage = globalThis.localStorage) {
  const error = clonedProfileState(storage).error
  if (!error) return 'ready'
  return error.code === 'storage_unavailable' ? 'unavailable' : 'damaged'
}

export function isClonedSpeechModelId(modelId) {
  return LANGUAGE_SPECS.some((language) => (
    modelId === `pocket-tts-clone-${language.id}`
  ))
}

export function resetClonedSpeechProfiles(storage = globalThis.localStorage) {
  if (!storage || typeof storage.removeItem !== 'function') {
    throw profileStorageError(
      'The saved voice library is unavailable.',
      undefined,
      'storage_unavailable',
    )
  }
  try {
    storage.removeItem(CLONED_PROFILES_KEY)
  } catch (error) {
    throw profileStorageError(
      'The saved voice library could not be reset.',
      error,
      'storage_unavailable',
    )
  }
}

function pcmFingerprint(value) {
  // This only invalidates an in-memory model cache; it is not an integrity
  // check. FNV-1a keeps the identity compact and deterministic for existing
  // profiles without rewriting their data.
  let hash = 0xcbf29ce484222325n
  for (let index = 0; index < value.length; index += 1) {
    hash ^= BigInt(value.charCodeAt(index))
    hash = BigInt.asUintN(64, hash * 0x100000001b3n)
  }
  return `${value.length.toString(36)}-${hash.toString(16).padStart(16, '0')}`
}

function clonedModel(profile) {
  const language = LANGUAGE_SPECS.find((item) => item.id === profile.languageId)
  const engine = cloningEngineFor(language.label)
  const profileBytes = encodedPcmBytes(profile.pcm16Base64)
  return Object.freeze({
    id: `pocket-tts-clone-${language.id}`,
    name: profile.name || 'My voice',
    engineId: engine.id,
    engine: 'Pocket TTS v2 · Q8',
    voice: profile.name || 'My voice',
    language: language.label,
    languageId: language.id,
    description: `Private cloned ${language.label} voice.`,
    sampleRate: 24_000,
    temperature: 0.3,
    sharedBytes: engine.storedBytes,
    profileBytes,
    storedBytes: engine.storedBytes,
    packages: Object.freeze([engine.package]),
    cloned: true,
    loadIdentity: `pocket-tts-clone-${language.id}:${pcmFingerprint(profile.pcm16Base64)}`,
    clonePcm16Base64: profile.pcm16Base64,
  })
}

export function speechModels(storage = globalThis.localStorage) {
  return [...builtInModels, ...readClonedProfiles(storage).map(clonedModel)]
}
export function speechModel(modelId, storage = globalThis.localStorage) {
  return speechModels(storage).find((model) => model.id === modelId) || null
}
export function speechModelPackages(model) { return model?.packages || [] }

function modelAssetBytes(model) {
  return Object.fromEntries(model.packages.flatMap((pkg) => (
    pkg.assets.map((item) => [item.id, item.bytes])
  )))
}

function bytesFromBase64(value) {
  const binary = globalThis.atob(value)
  const bytes = new Uint8Array(binary.length)
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index)
  return bytes
}

export function hasUsableCloneSignal(samples) {
  if (!(samples instanceof Float32Array) || samples.length === 0) return false
  let total = 0
  let min = Infinity
  let max = -Infinity
  for (let index = 0; index < samples.length; index += 1) {
    const sample = samples[index]
    if (!Number.isFinite(sample) || Math.abs(sample) > 1) return false
    total += sample
    min = Math.min(min, sample)
    max = Math.max(max, sample)
  }
  if (max - min < MIN_CLONE_SIGNAL_RANGE) return false
  const mean = total / samples.length
  let variance = 0
  for (let index = 0; index < samples.length; index += 1) {
    const difference = samples[index] - mean
    variance += difference * difference
  }
  return Math.sqrt(variance / samples.length) >= MIN_CLONE_SIGNAL_RMS
}

function clonePcmSamples(pcm16Base64) {
  let bytes
  try { bytes = bytesFromBase64(pcm16Base64) } catch (error) {
    throw profileStorageError('The saved voice recording is damaged.', error)
  }
  if (bytes.byteLength < MIN_CLONE_PCM_BYTES
    || bytes.byteLength > MAX_CLONE_PCM_BYTES
    || bytes.byteLength % 2 !== 0) {
    throw profileStorageError('The saved voice recording is damaged.')
  }
  const pcm16 = new Int16Array(bytes.buffer, bytes.byteOffset, Math.floor(bytes.byteLength / 2))
  const samples = new Float32Array(pcm16.length)
  for (let index = 0; index < pcm16.length; index += 1) samples[index] = pcm16[index] / 32_768
  return samples
}

function modelCloneSamples(model) {
  if (!model?.cloned) return null
  const samples = clonePcmSamples(model.clonePcm16Base64)
  if (!hasUsableCloneSignal(samples)) {
    throw profileStorageError(
      'The saved voice recording contains no audible speech. Record it again.',
      undefined,
      'silent_recording',
    )
  }
  return samples
}

export function speechModelLoadSnapshot(modelId, storage = globalThis.localStorage) {
  const model = speechModel(modelId, storage)
  if (!model) return null
  return Object.freeze({
    modelId: model.id,
    identity: model.loadIdentity || model.id,
    assetBytes: modelAssetBytes(model),
    temperature: model.temperature || 0.3,
    clonedVoiceSamples: modelCloneSamples(model),
    packages: model.packages,
    storedBytes: model.storedBytes,
  })
}

// The bare engine for one language (tokenizer + model, no built-in voice). A
// consumer that supplies its own voice recording — a server-stored clone owned
// by the Voice app — streams this and passes the recording straight to the
// worker, so cloned voices no longer depend on the shell's local storage.
export function speechEngineLoadSnapshot(engineId) {
  const engine = speechEngine(engineId)
  if (!engine) return null
  const assetBytes = Object.fromEntries(engine.package.assets.map((item) => [item.id, item.bytes]))
  return Object.freeze({
    modelId: engine.id,
    identity: engine.id,
    assetBytes,
    temperature: 0.3,
    clonedVoiceSamples: null,
    packages: Object.freeze([engine.package]),
    storedBytes: engine.storedBytes,
  })
}

export function saveClonedSpeechProfile(profile, storage = globalThis.localStorage) {
  const current = clonedProfileState(storage)
  if (current.error) throw current.error
  const saved = normalizeClonedProfile(profile)
  if (!saved) throw new TypeError('The cloned voice profile is invalid.')
  if (!hasUsableCloneSignal(clonePcmSamples(saved.pcm16Base64))) {
    const error = new TypeError('The cloned voice profile contains no audible speech.')
    error.code = 'silent_recording'
    throw error
  }
  const next = [...current.profiles.filter((item) => item.languageId !== saved.languageId), saved]
  storage?.setItem?.(CLONED_PROFILES_KEY, JSON.stringify(next))
  return clonedModel(saved)
}

export function removeClonedSpeechProfile(model, storage = globalThis.localStorage) {
  if (!model?.cloned) return false
  const current = clonedProfileState(storage)
  if (current.error) throw current.error
  const remaining = current.profiles.filter((item) => item.languageId !== model.languageId)
  storage?.setItem?.(CLONED_PROFILES_KEY, JSON.stringify(remaining))
  return true
}

export function publicSpeechModel(model) {
  return model ? {
    id: model.id, name: model.name, engineId: model.engineId, engine: model.engine,
    voice: model.voice, language: model.language, description: model.description,
    sampleRate: model.sampleRate, sharedBytes: model.sharedBytes,
    profileBytes: model.profileBytes, storedBytes: model.storedBytes, cloned: Boolean(model.cloned),
    retired: Boolean(model.retired),
  } : null
}

export function publicSpeechEngine(engine) {
  return engine ? {
    id: engine.id, name: engine.name, delivery: engine.delivery,
    languages: [...engine.languages], storedBytes: engine.storedBytes,
  } : null
}
