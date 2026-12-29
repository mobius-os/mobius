import { SpeechGenerationOwnership } from './speechGenerationOwnership.js'
import initPhononRuntime, {
  allocate_model_weights as allocateModelWeights,
  free_allocated_model_weights as freeAllocatedModelWeights,
  model_load_from_allocated_weights as modelLoadFromAllocatedWeights,
} from './phononTtsRuntime.js'
import { englishSpokenText } from './englishSpokenText.js'
import { pocketSpokenText } from './pocketSpokenText.js'
import { ModelUnpacker, unpacked } from './speechModelPacking.js'
import { MAX_ASSET_BYTES, reviewedAssetBytes, StreamedAssets } from './speechWorkerAssets.js'
import { phononWasmUrl } from './speechWorkerAsset.js'
import { VoiceEncoder } from './voiceCopy/voiceEncoder.js'

// Kyutai's Pocket TTS, in every language Möbius offers, isolated in a dedicated
// worker. It runs on Gradium's open-source phonon-tts engine (vendored,
// single-threaded CPU build), which reads Pocket TTS models. Model assets arrive
// from Möbius's checksum-verified device cache; the worker never fetches those.
//
// Voices are small precomputed files, or prints copied from a recording. The same
// script makes those prints (`copy-voice`), in a worker of its own.

const REQUIRED_ASSETS = Object.freeze(['tokenizer', 'config', 'model', 'voice'])
// The languages whose text normalisation (numbers, dates, symbols) the engine
// is asked for. Each model's config names its own.
const LANGUAGES = Object.freeze(['en', 'nl', 'fr', 'de', 'it', 'pt', 'es'])
// phonon-tts's own default, so the same text gives the same audio here as in
// Gradium's other runtimes.
const DEFAULT_SEED = 4242424242424242n
// A consumer running the engine inside an opaque-origin app frame builds this
// worker from a Blob, whose script has no base to resolve against, so it sends
// the absolute binary URL in `load-start` instead.
const SIMD_WASM_URL = './phonon-tts-simd.wasm'

let assets = null
let model = null
let voiceIndex = 0
let sampleRate = 24_000
let language = 'en'
let modelUnpacker = null
let generationTemperature = 0.3
let runtimeReady = false
const generation = new SpeechGenerationOwnership()
// The model refuses a call while a generation step is pending, so a request
// that replaces a cancelled one waits for that step to return first.
let generationTail = Promise.resolve()

function post(type, value = {}, transfer = []) {
  globalThis.postMessage({ type, ...value }, transfer)
}

function errorValue(error) {
  return { name: error?.name || 'Error', message: error?.message || 'Speech stopped unexpectedly.' }
}

// A macrotask without the 4 ms clamp nested timeouts get: one frame is 80 ms
// of audio, so the clamp alone would cost several percent of real time.
const yieldChannel = new MessageChannel()
const yieldQueue = []
yieldChannel.port1.onmessage = () => yieldQueue.shift()?.()
function yieldToEventLoop() {
  return new Promise((resolve) => {
    yieldQueue.push(resolve)
    yieldChannel.port2.postMessage(null)
  })
}

async function prepareRuntime(wasmUrl, expectedAssetBytes) {
  if (!runtimeReady) {
    const url = phononWasmUrl(wasmUrl || new URL(SIMD_WASM_URL, globalThis.location.href).href)
    try {
      await initPhononRuntime({ module_or_path: url })
    } catch (error) {
      const detail = error?.message || String(error)
      throw new Error(/content security policy/i.test(detail)
        ? 'This page\'s security policy does not allow WebAssembly, so the speech engine cannot start.'
        : `The speech engine could not start: ${detail}`)
    }
    runtimeReady = true
  }
  modelUnpacker = new ModelUnpacker(
    expectedAssetBytes.model, allocateModelWeights, { maxBytes: MAX_ASSET_BYTES },
  )
  assets = new StreamedAssets(expectedAssetBytes, (id) => (id === 'model' ? modelUnpacker : null))
}

function modelLanguage(config) {
  const [named] = JSON.parse(new TextDecoder().decode(config)).languages || []
  if (!LANGUAGES.includes(named)) throw new Error('This speech model needs a newer version of Möbius.')
  return named
}

async function finishLoad() {
  if (!assets?.complete(REQUIRED_ASSETS)) throw new Error('The saved speech model is incomplete.')
  post('load-progress', { stage: 'preparing' })
  language = modelLanguage(assets.get('config'))
  const { allocation } = modelUnpacker
  modelUnpacker = null
  model = await modelLoadFromAllocatedWeights(
    allocation, assets.get('tokenizer'), assets.get('config'), 'q8', language,
  )
  voiceIndex = model.add_voice(unpacked(assets.get('voice'), { maxBytes: MAX_ASSET_BYTES }))
  sampleRate = model.sample_rate()
  assets.clear()
  assets = null
  post('load-complete', { backend: 'wasm-phonon-q8-worker', sampleRate })
}

/** Whether there is anything to read aloud: an emoji or a divider has nothing. */
function hasSpeech(text) {
  return /[\p{L}\p{N}]/u.test(text)
}

async function generate(text, requestId) {
  if (!model) throw new Error('The speech reader is not ready.')
  generation.claim(requestId)
  const previous = generationTail
  let settled
  generationTail = new Promise((resolve) => { settled = resolve })
  try {
    await previous
    if (!generation.owns(requestId)) return
    // The engine normalises the text, splits it at sentences and bounds each
    // piece's length itself, so there is no end-of-speech guardrail to add.
    const spoken = language === 'en' ? englishSpokenText(text) : pocketSpokenText(text, language)
    // It refuses text with nothing to say. An emoji or a divider between
    // two paragraphs must pass in silence, not end the whole reading.
    if (!hasSpeech(spoken)) {
      post('generate-complete', { requestId })
      return
    }
    model.start_generation(voiceIndex, spoken, generationTemperature, DEFAULT_SEED)
    chunks: while (generation.owns(requestId)) {
      if (model.next_chunk() === undefined) break
      while (generation.owns(requestId)) {
        const frame = await model.generation_step()
        if (!frame) continue chunks
        post('audio', { requestId, samples: frame }, [frame.buffer])
        // Lets cancel-generate land between frames.
        await yieldToEventLoop()
      }
    }
    if (!generation.owns(requestId)) return
    post('generate-complete', { requestId })
  } catch (error) {
    if (generation.owns(requestId)) post('generate-error', { requestId, error: errorValue(error) })
  } finally {
    try { model?.stop_generation() } catch { /* a trapped module throws on every call */ }
    generation.release(requestId)
    settled()
  }
}

async function copyVoice(encoder, samples) {
  const ear = await VoiceEncoder.load(unpacked(encoder, { maxBytes: MAX_ASSET_BYTES }))
  const print = ear.encode(samples, {
    onProgress: (share) => post('copy-progress', { percent: Math.round(share * 100) }),
  })
  post('copy-complete', { print }, [print.buffer])
}

globalThis.onmessage = ({ data: message }) => {
  if (!message || typeof message !== 'object') return
  if (message.type === 'cancel-generate') {
    generation.cancel()
    try { model?.stop_generation() } catch { /* applied when the pending step returns */ }
    return
  }
  if (message.type === 'dispose') {
    generation.cancel()
    try { model?.free?.() } catch {}
    try { freeAllocatedModelWeights(modelUnpacker?.allocation) } catch {}
    globalThis.close()
    return
  }
  Promise.resolve().then(async () => {
    if (message.type === 'load-start') {
      generationTemperature = Number.isFinite(message.temperature)
        ? Math.max(0.05, Math.min(1.5, message.temperature))
        : 0.3
      const expected = reviewedAssetBytes(message.assetBytes, [REQUIRED_ASSETS])
      await prepareRuntime(typeof message.wasmUrl === 'string' ? message.wasmUrl : '', expected)
      post('load-ready')
    } else if (message.type === 'asset-chunk') {
      if (!assets) throw new Error('The speech cache returned an invalid chunk.')
      assets.accept(message)
      post('chunk-accepted', { chunkId: message.chunkId })
    } else if (message.type === 'load-finish') await finishLoad()
    else if (message.type === 'generate') await generate(message.text, message.requestId)
    else if (message.type === 'copy-voice') await copyVoice(message.encoder, message.samples)
  }).catch((error) => post('worker-error', { requestId: message.requestId, error: errorValue(error) }))
}
