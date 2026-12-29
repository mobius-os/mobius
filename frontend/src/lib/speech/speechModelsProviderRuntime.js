import {
  addCopiedVoice,
  copyVoice,
  installSpeechEngine,
  installSpeechModel,
  installSpeechProfile,
  removeSpeechEngine,
  removeSpeechModel,
  selectSpeechModel,
  speechModelCatalog,
  streamSpeechModel,
} from './speechModelStore.js'
import {
  DEFAULT_SPEECH_ENGINE_ID,
  DEFAULT_SPEECH_MODEL_ID,
  recordingUnsupported,
  speechModelLoadSnapshot,
} from './speechModels.js'

function speechError(code, message, name = 'CapabilityError') {
  const error = new Error(message)
  error.code = code
  error.name = name
  return error
}

function abortError() {
  return speechError('aborted', 'Speech-model operation stopped.', 'AbortError')
}

export function openSpeechModelsCapability({
  appId,
  input,
  declaration,
  channel,
  storage = globalThis.localStorage,
  dependencies,
}) {
  const operation = input?.operation || 'catalog'
  const controller = new AbortController()
  let allowStart = () => {}
  const started = new Promise((resolve) => { allowStart = resolve })
  // A frame-owned worker copies each incoming model chunk into its Wasm
  // allocation. Do not release the next chunk until that copy is acknowledged:
  // otherwise the frame queue can briefly hold an entire model.
  let acknowledgeChunk = null
  const waitForChunkAcknowledgement = () => new Promise((resolve) => {
    acknowledgeChunk = resolve
  })
  const releaseChunk = () => {
    const acknowledge = acknowledgeChunk
    acknowledgeChunk = null
    acknowledge?.()
  }
  const modelId = input?.modelId || DEFAULT_SPEECH_MODEL_ID
  const engineId = input?.engineId || DEFAULT_SPEECH_ENGINE_ID
  const progress = (value) => channel.event('progress', value)
  const options = {
    appId, declaration, signal: controller.signal, onProgress: progress, storage, dependencies,
  }
  const task = Promise.resolve().then(async () => {
    if (operation === 'catalog') return speechModelCatalog(options)
    if (operation === 'install-engine') return installSpeechEngine(engineId, options)
    if (operation === 'install-profile') return installSpeechProfile(modelId, options)
    if (operation === 'install') return installSpeechModel(modelId, options)
    if (operation === 'select') return selectSpeechModel(modelId, options)
    // Stream the bytes of a model this device already holds, so a consumer can
    // run the engine in its own frame. A document's Content-Security-Policy
    // governs the workers it spawns, and the shell's is not always the policy
    // that permits WebAssembly, so synthesis cannot only ever live here.
    if (operation === 'read') {
      if (input?.engineId) throw recordingUnsupported()
      const snapshot = speechModelLoadSnapshot(modelId, storage)
      if (!snapshot) {
        throw speechError(
          'not_installed',
          'Download this voice on this device before reading it.',
          'NotFoundError',
        )
      }
      channel.event('manifest', {
        // Which engine reads these bytes: its worker and binary, all served
        // by Möbius. A consumer starts that worker before any byte arrives.
        runtime: { ...snapshot.runtime },
        assetBytes: snapshot.assetBytes,
        temperature: snapshot.temperature,
      })
      // The consumer needs the manifest to size its buffer, and the bytes must
      // not start arriving until that buffer exists. Waiting for its `start`
      // both sequences the two and keeps the model from piling up in the
      // consumer's memory while its engine is still warming up.
      await started
      await streamSpeechModel(snapshot, {
        ...options,
        signal: controller.signal,
        onProgress: (percent) => progress({ percent }),
        // Hand each chunk straight to the consumer; buffering the whole model
        // here would duplicate 148 MB before it ever reaches the engine.
        onChunk: async (value) => {
          channel.event('chunk', value, [value.bytes])
          await waitForChunkAcknowledgement()
        },
      })
      return { modelId: snapshot.modelId, assetBytes: snapshot.assetBytes }
    }
    if (operation === 'copy-voice') return copyVoice(input, options)
    if (operation === 'add-copied-voice') return addCopiedVoice(input, options)
    if (operation === 'save-clone') throw recordingUnsupported()
    if (operation === 'remove') {
      const [{ disposeSpeechEngine }, value] = await Promise.all([
        import('./speechProviderRuntime.js'),
        removeSpeechModel(modelId, options),
      ])
      disposeSpeechEngine()
      return value
    }
    if (operation === 'remove-engine') {
      const [{ disposeSpeechEngine }, value] = await Promise.all([
        import('./speechProviderRuntime.js'),
        removeSpeechEngine(engineId, options),
      ])
      disposeSpeechEngine()
      return value
    }
    throw speechError('invalid_request', 'Unknown speech-model operation.', 'TypeError')
  })
  channel.ready({ state: 'starting', operation })
  task.then(channel.result).catch(channel.error)
  return {
      control(action) {
        if (action === 'start') allowStart()
        if (action === 'chunk-accepted') releaseChunk()
        if (action === 'cancel' && !controller.signal.aborted) {
          releaseChunk()
          allowStart()
          controller.abort(abortError())
      }
    },
  }
}
