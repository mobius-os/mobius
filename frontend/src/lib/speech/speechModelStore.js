import { createDeviceAssetCacheProvider, retainDeviceAssetPackages } from '../deviceAssetCache.js'
import {
  DEFAULT_SPEECH_ENGINE_ID,
  DEFAULT_SPEECH_MODEL_ID,
  publicSpeechEngine,
  publicSpeechModel,
  RETIRED_CLONED_PROFILES_KEY,
  SPEECH_MODEL_ORIGINS,
  SPEECH_MODEL_PARTITION,
  SPEECH_MODEL_STORAGE_LIMITS,
  VOICE_COPYING_PACKAGES,
  replacementSpeechModel,
  speechEngine,
  speechEngines,
  speechModel,
  speechModelPackages,
  speechModels,
  speechPackageKeys,
} from './speechModels.js'
import { copiedVoices, forgetCopiedVoice, roomForCopiedVoice, saveCopiedVoice } from './copiedVoices.js'
import { SPEECH_PITCH_WORKLET_URL } from './speechPitchAsset.js'
import { copiedVoiceFile, readVoicePrint, writeVoicePrint } from './voiceCopy/voicePrint.js'
import { voicePrintInWorker } from './voiceCopy/voicePrintWorker.js'
import { voicePrompt } from './voiceCopy/voicePrompt.js'

const ACTIVE_MODEL_KEY = 'mobius:speech:active-model:v1'

function speechError(code, message, name = 'CapabilityError') {
  const error = new Error(message)
  error.code = code
  error.name = name
  return error
}

function requireModel(modelId, storage) {
  const model = speechModel(modelId, storage)
  if (!model) throw speechError('invalid_request', 'Unknown speech model.', 'TypeError')
  return model
}

function requireEngine(engineId) {
  const engine = speechEngine(engineId)
  if (!engine) throw speechError('invalid_request', 'Unknown speech engine.', 'TypeError')
  return engine
}

function invokeAssetOperation({
  appId,
  declaration,
  pkg,
  operation,
  signal,
  onChunk,
  onProgress,
  dependencies,
}) {
  const provider = createDeviceAssetCacheProvider({
    appId,
    partitionId: SPEECH_MODEL_PARTITION,
    ...dependencies,
  })
  let control
  let consumerError = null
  let removeAbort = () => {}
  const result = new Promise((resolve, reject) => {
    control = provider.open({
      input: { operation, package: pkg },
      declaration: { ...declaration, download_origins: SPEECH_MODEL_ORIGINS },
      channel: {
        ready() {},
        event(name, value) {
          if (name === 'progress') onProgress?.(value)
          if (name !== 'chunk') return
          Promise.resolve(onChunk?.(value)).then(
            () => control.control('next'),
            (error) => {
              consumerError = error
              control.control('cancel')
            },
          )
        },
        result(value) { consumerError ? reject(consumerError) : resolve(value) },
        error: reject,
      },
    })
    if (signal) {
      const cancel = () => control.control('cancel')
      if (signal.aborted) cancel()
      else signal.addEventListener('abort', cancel, { once: true })
      removeAbort = () => signal.removeEventListener('abort', cancel)
    }
  })
  return result.finally(removeAbort)
}

function activeStorage(storage = globalThis.localStorage) {
  return {
    get() {
      try { return storage?.getItem?.(ACTIVE_MODEL_KEY) || DEFAULT_SPEECH_MODEL_ID } catch {
        return DEFAULT_SPEECH_MODEL_ID
      }
    },
    set(value) {
      try { storage?.setItem?.(ACTIVE_MODEL_KEY, value) } catch {}
    },
    clear(value) {
      try {
        if (storage?.getItem?.(ACTIVE_MODEL_KEY) === value) storage.removeItem(ACTIVE_MODEL_KEY)
      } catch {}
    },
  }
}

function packageBytes(pkg) {
  return pkg.assets.reduce((total, asset) => total + asset.bytes, 0)
}

function combinedState(states) {
  const cachedBytes = states.reduce((total, value) => total + value.cachedBytes, 0)
  const totalBytes = states.reduce((total, value) => total + value.totalBytes, 0)
  const cachedChunks = states.reduce((total, value) => total + value.cachedChunks, 0)
  const totalChunks = states.reduce((total, value) => total + value.totalChunks, 0)
  return {
    state: states.every((value) => value.state === 'ready')
      ? 'ready'
      : (cachedBytes > 0 ? 'partial' : 'missing'),
    cachedBytes,
    totalBytes,
    cachedChunks,
    totalChunks,
    persistence: states.every((value) => value.persistence === 'persistent')
      ? 'persistent'
      : 'best-effort',
  }
}

function statusPackage(pkg, options = {}) {
  return invokeAssetOperation({
    ...options,
    declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
    pkg,
    operation: 'status',
  })
}

export async function speechModelStatus(modelId, options = {}) {
  const model = requireModel(modelId, options.storage)
  const states = []
  for (const pkg of speechModelPackages(model)) states.push(await statusPackage(pkg, options))
  return { ...publicSpeechModel(model), ...combinedState(states) }
}

export async function speechEngineStatus(engineId = DEFAULT_SPEECH_ENGINE_ID, options = {}) {
  const engine = requireEngine(engineId)
  const state = await statusPackage(engine.package, options)
  return { ...publicSpeechEngine(engine), ...state }
}

// This device's copies of recordings that a retired model spoke from. Voice
// holds the recordings themselves, so give this space back.
function forgetClonedProfiles(storage = globalThis.localStorage) {
  try { storage?.removeItem?.(RETIRED_CLONED_PROFILES_KEY) } catch {}
}

export async function speechModelCatalog(options = {}) {
  const storage = activeStorage(options.storage)
  const available = speechModels(options.storage)
  forgetClonedProfiles(options.storage)
  // Freeing a retired voice's download must never stop the others from
  // speaking. This also frees every language download that newer files replaced.
  await retainDeviceAssetPackages(SPEECH_MODEL_PARTITION, speechPackageKeys(), options.dependencies)
    .catch(() => {})
  const engineStates = new Map()
  for (const engine of speechEngines()) {
    engineStates.set(engine.id, await statusPackage(engine.package, options))
  }
  const { encoder, prompts } = VOICE_COPYING_PACKAGES
  const promptsState = await statusPackage(prompts, options)
  const copyingStates = [await statusPackage(encoder, options), promptsState]
  const values = []
  for (const model of available) {
    const voiceState = model.copy ? promptsState : await statusPackage(speechModelPackages(model)[1], options)
    values.push({
      ...publicSpeechModel(model),
      ...combinedState([engineStates.get(model.engineId), voiceState]),
      profileState: voiceState.state,
      profileCachedBytes: voiceState.cachedBytes,
      profileCachedChunks: voiceState.cachedChunks,
      profileTotalChunks: voiceState.totalChunks,
      profilePersistence: voiceState.persistence,
    })
  }
  // A retired voice becomes its closest replacement. Its device waits for that
  // one instead of reading in another language it happens to hold.
  const saved = storage.get()
  const replacement = values.some((model) => model.id === saved) ? null : replacementSpeechModel(saved)
  const requested = replacement?.id || saved
  const ready = values.filter((model) => (
    model.state === 'ready' && (!replacement || model.language === replacement.language)
  ))
  const active = ready.find((model) => model.id === requested) || ready[0] || null
  return {
    activeModelId: active?.id || requested,
    engines: speechEngines().map((engine) => ({
      ...publicSpeechEngine(engine),
      ...engineStates.get(engine.id),
    })),
    // What recording a voice still has to download.
    copying: { storedBytes: packageBytes(encoder) + packageBytes(prompts), ...combinedState(copyingStates) },
    models: values,
  }
}

function playbackModel(model) {
  return model ? {
    id: model.id,
    name: model.name,
    language: model.language,
    sampleRate: model.sampleRate,
  } : null
}

export async function speechPlaybackCatalog(options = {}) {
  const catalog = await speechModelCatalog(options)
  const active = catalog.models.find((model) => (
    model.id === catalog.activeModelId && model.state === 'ready'
  )) || null
  return {
    activeModel: playbackModel(active),
    playback: {
      pitchPreserving: true,
      workletUrl: SPEECH_PITCH_WORKLET_URL,
    },
  }
}

export async function installSpeechEngine(engineId = DEFAULT_SPEECH_ENGINE_ID, {
  appId,
  declaration,
  onProgress,
  ...options
} = {}) {
  const engine = requireEngine(engineId)
  await invokeAssetOperation({
    ...options,
    appId,
    declaration,
    pkg: engine.package,
    operation: 'install',
    onProgress,
  })
  onProgress?.({ downloadedBytes: engine.storedBytes, totalBytes: engine.storedBytes })
  return speechEngineStatus(engine.id, options)
}

export async function installSpeechProfile(modelId, {
  appId,
  declaration,
  storage,
  onProgress,
  ...options
} = {}) {
  const model = requireModel(modelId, storage)
  const [, profile] = speechModelPackages(model)
  await invokeAssetOperation({
    ...options,
    appId,
    declaration,
    pkg: profile,
    operation: 'install',
    onProgress,
  })
  onProgress?.({ downloadedBytes: model.profileBytes, totalBytes: model.profileBytes })
  const status = await speechModelStatus(model.id, { ...options, storage })
  if (status.state === 'ready') activeStorage(storage).set(model.id)
  return status
}

export async function installSpeechModel(modelId, {
  appId,
  declaration,
  storage,
  onProgress,
  ...options
} = {}) {
  const model = requireModel(modelId, storage)
  let completedBytes = 0
  for (const pkg of speechModelPackages(model)) {
    await invokeAssetOperation({
      ...options,
      appId,
      declaration,
      pkg,
      operation: 'install',
      onProgress(value) {
        onProgress?.({
          ...value,
          downloadedBytes: completedBytes + value.downloadedBytes,
          totalBytes: model.storedBytes,
        })
      },
    })
    completedBytes += packageBytes(pkg)
  }
  onProgress?.({ downloadedBytes: model.storedBytes, totalBytes: model.storedBytes })
  activeStorage(storage).set(model.id)
  return speechModelStatus(model.id, { ...options, storage })
}

export async function selectSpeechModel(modelId, options = {}) {
  const status = await speechModelStatus(modelId, options)
  if (status.state !== 'ready') {
    throw speechError(
      'not_installed',
      'Download this voice on this device before selecting it.',
      'NotFoundError',
    )
  }
  activeStorage(options.storage).set(modelId)
  return { activeModelId: modelId }
}

export async function removeSpeechModel(modelId, {
  appId,
  declaration,
  storage,
  ...options
} = {}) {
  const model = requireModel(modelId, storage)
  if (model.copy) return removeCopiedVoice(model, { appId, declaration, storage, ...options })
  const [, voicePackage] = speechModelPackages(model)
  const value = await invokeAssetOperation({
    ...options,
    appId,
    declaration,
    pkg: voicePackage,
    operation: 'remove',
  })
  activeStorage(storage).clear(modelId)
  return { ...publicSpeechModel(model), ...value }
}

export async function removeSpeechEngine(engineId, {
  appId,
  declaration,
  storage,
  ...options
} = {}) {
  const engine = requireEngine(engineId)
  const value = await invokeAssetOperation({
    ...options,
    appId,
    declaration,
    pkg: engine.package,
    operation: 'remove',
  })
  const active = activeStorage(storage)
  for (const model of speechModels(storage)) {
    if (model.engineId === engine.id) active.clear(model.id)
  }
  return { ...publicSpeechEngine(engine), ...value }
}

// A copied voice leaves every language at once, and the last one takes the
// copying downloads with it.
async function removeCopiedVoice(model, { appId, declaration, storage, ...options }) {
  const active = activeStorage(storage)
  for (const other of speechModels(storage)) {
    if (other.copy?.id === model.copy.id) active.clear(other.id)
  }
  forgetCopiedVoice(model.copy.id, storage)
  await removeUnusedCopying({ appId, declaration, storage, ...options })
  return publicSpeechModel(model)
}

async function removeUnusedCopying({ storage, ...options }) {
  if (copiedVoices(storage).length > 0) return
  for (const pkg of Object.values(VOICE_COPYING_PACKAGES)) {
    await invokeAssetOperation({ ...options, pkg, operation: 'remove' })
  }
}

/** The bytes of a small package this device holds, whole. */
async function readPackage(pkg, options) {
  const [asset] = pkg.assets
  const bytes = new Uint8Array(asset.bytes)
  await invokeAssetOperation({
    ...options,
    declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
    pkg,
    operation: 'read',
    onProgress: undefined,
    onChunk: (chunk) => bytes.set(new Uint8Array(chunk.bytes), chunk.offset),
  })
  return bytes
}

/**
 * Turns a recording (mono, 24 kHz) into a voice that speaks every language, and
 * keeps it on this device. The result carries its print, so the caller can hand
 * the same voice to another device, which then needs no recording.
 *
 * An interrupted download is kept to carry on from, like any other. Once it is
 * whole, a failed copy takes it away again unless another copied voice needs it.
 */
export async function copyVoice({ id, name, samples }, {
  appId, declaration, storage, onProgress, makePrint = voicePrintInWorker, ...options
} = {}) {
  roomForCopiedVoice({ id, name }, storage)
  const prompt = voicePrompt(samples)
  const packages = Object.values(VOICE_COPYING_PACKAGES)
  const totalBytes = packages.reduce((total, pkg) => total + packageBytes(pkg), 0)
  let completedBytes = 0
  for (const pkg of packages) {
    await invokeAssetOperation({
      ...options,
      appId,
      declaration,
      pkg,
      operation: 'install',
      onProgress: (value) => onProgress?.({
        stage: 'downloading', downloadedBytes: completedBytes + value.downloadedBytes, totalBytes,
      }),
    })
    completedBytes += packageBytes(pkg)
  }
  try {
    const print = await makePrint({
      encoder: await readPackage(VOICE_COPYING_PACKAGES.encoder, options),
      samples: prompt,
      signal: options.signal,
      onProgress: (percent) => onProgress?.({ stage: 'copying', percent }),
    })
    const voice = saveCopiedVoice({ id, name, print: writeVoicePrint(print) }, storage)
    return { id: voice.id, name: voice.name, print: voice.print }
  } catch (error) {
    await removeUnusedCopying({ ...options, appId, declaration, storage, signal: undefined }).catch(() => {})
    throw error
  }
}

/** Keeps a voice another device already copied. */
export function addCopiedVoice({ id, name, print }, { storage } = {}) {
  const voice = saveCopiedVoice({ id, name, print }, storage)
  return { id: voice.id, name: voice.name }
}

export async function streamSpeechModel(snapshot, options = {}) {
  let transferred = 0
  const deliver = async (value) => {
    transferred += value?.bytes?.byteLength || 0
    options.onProgress?.(Math.max(1, Math.min(96, Math.round(transferred / snapshot.streamedBytes * 96))))
    await options.onChunk?.(value)
  }
  const [engine, voice] = snapshot.packages
  for (const pkg of snapshot.copy ? [engine] : [engine, voice]) {
    await invokeAssetOperation({
      ...options,
      declaration: { limits: SPEECH_MODEL_STORAGE_LIMITS },
      pkg,
      operation: 'read',
      onChunk: deliver,
    })
  }
  if (snapshot.copy) {
    const { buffer } = copiedVoiceFile(
      readVoicePrint(snapshot.copy.print), await readPackage(voice, options), snapshot.promptIndex,
    )
    await deliver({ assetId: 'voice', index: 0, offset: 0, totalBytes: buffer.byteLength, bytes: buffer })
  }
  return snapshot
}
