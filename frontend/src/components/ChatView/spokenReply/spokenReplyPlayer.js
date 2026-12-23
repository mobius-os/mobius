/* Reads one spoken reply at a time, and fetches a voice when the device has
   none. The state lives here rather than in the block, so a voice keeps
   downloading while the owner moves between chats. */

import { normalizeSpeechInput } from '../../../lib/speech/speechDocument.js'
import { chooseVoice } from './voiceChoice.js'

const IDLE = Object.freeze({ key: '', phase: 'idle' })
const SPEAKING = new Set(['loading', 'playing', 'paused'])
const MAX_SPOKEN_CHARS = 5_000

async function loadSpeechModules() {
  const [{ synthesizeSpeech }, { installSpeechModel, speechModelCatalog }, { SPEECH_MODEL_STORAGE_LIMITS }] = await Promise.all([
    import('../../../lib/speech/speechProviderRuntime.js'),
    import('../../../lib/speech/speechModelStore.js'),
    import('../../../lib/speech/speechModels.js'),
  ])
  return { synthesizeSpeech, installSpeechModel, speechModelCatalog, limits: SPEECH_MODEL_STORAGE_LIMITS }
}

// On iPhone the default session follows the ring switch; speech the owner
// asked for should be heard either way.
function setAudioSession(type) {
  try { if (globalThis.navigator?.audioSession) globalThis.navigator.audioSession.type = type } catch { /* a preference only */ }
}

/** Phases: idle, checking (which voices are here), setup (none fits: `offers`,
 *  `fallback`), downloading (`percent`), loading (`percent`), playing, paused
 *  and error. `key` names the reply the phase belongs to. */
export function createSpokenReplyPlayer({
  loadModules = loadSpeechModules,
  createContext = () => new (globalThis.AudioContext || globalThis.webkitAudioContext)(),
} = {}) {
  let state = IDLE
  let run = null
  let download = null
  const listeners = new Set()
  const mounted = new Map()

  const publish = next => {
    state = next
    for (const listener of listeners) listener()
  }

  // Called inside the owner's tap, before anything is awaited: browsers only
  // let audio start from a gesture.
  const startRun = (key, document) => {
    endRun()
    const next = { key, document, context: null, abort: new AbortController(), sources: new Set(), nextAt: 0, spoken: false }
    run = next
    try {
      next.context = createContext()
      setAudioSession('playback')
      Promise.resolve(next.context.resume()).catch(() => {})
    } catch {
      run = null
      publish({ key, phase: 'error', error: 'This browser cannot play spoken replies.' })
      return null
    }
    return next
  }

  function endRun() {
    const ended = run
    run = null
    if (!ended) return
    ended.abort.abort()
    for (const source of ended.sources) { try { source.stop() } catch { /* not started */ } }
    ended.sources.clear()
    if (ended.context && ended.context.state !== 'closed') Promise.resolve(ended.context.close()).catch(() => {})
    setAudioSession('auto')
  }

  const failRun = (current, error, fallback) => {
    if (run !== current) return
    const { key } = current
    endRun()
    publish(error?.name === 'AbortError' ? IDLE : { key, phase: 'error', error: error?.message || fallback })
  }

  async function speak(current, voice, { synthesizeSpeech }) {
    const { key, context } = current
    publish({ key, phase: 'loading', voice, percent: 0 })
    const finishWhenHeard = () => {
      if (run === current && current.spoken && !current.sources.size) {
        endRun()
        publish(IDLE)
      }
    }
    try {
      const synthesis = synthesizeSpeech({
        document: current.document,
        modelId: voice.id,
        maxTextChars: MAX_SPOKEN_CHARS,
        signal: current.abort.signal,
        onLoading({ stage, percent = 0 } = {}) {
          if (run === current && state.phase === 'loading' && stage !== 'generating') {
            publish({ ...state, percent: Math.round(percent) })
          }
        },
        onAudio(samples) {
          if (run !== current || !samples?.length) return
          const buffer = context.createBuffer(1, samples.length, voice.sampleRate || 24_000)
          buffer.copyToChannel(samples, 0)
          const source = context.createBufferSource()
          source.buffer = buffer
          source.connect(context.destination)
          source.onended = () => { current.sources.delete(source); finishWhenHeard() }
          current.sources.add(source)
          const startAt = Math.max(current.nextAt, context.currentTime + 0.08)
          current.nextAt = startAt + buffer.duration
          source.start(startAt)
          if (state.phase === 'loading') {
            // Audio that never got to start (an interrupted phone, or a tap
            // too long ago) waits for the owner's next tap.
            publish({ key, phase: context.state === 'running' ? 'playing' : 'paused', voice })
          }
        },
        onBoundary({ pauseAfterMs } = {}) {
          if (run === current && pauseAfterMs > 0) current.nextAt += pauseAfterMs / 1000
        },
      })
      await synthesis.result
      current.spoken = true
      finishWhenHeard()
    } catch (error) {
      failRun(current, error, 'This reply could not be read aloud.')
    }
  }

  // `picked` is the voice whose download just ended early: still their choice.
  const offerSetup = (key, choice, { picked = '', error = '' } = {}) => publish({
    key, phase: 'setup', offers: choice.offers, fallback: choice.fallback, picked, error,
  })

  const documentVoice = async (modules, document) => chooseVoice(await modules.speechModelCatalog(), document.locale)

  /** Read a reply, or open its setup when this device has no fitting voice. */
  async function listen({ key, document }) {
    if (download) {
      // One voice downloads at a time; it now reads this reply instead.
      download.key = key
      download.document = document
      publish({ key, phase: 'downloading', voice: download.voice, percent: download.percent })
      return
    }
    const current = startRun(key, document)
    if (!current) return
    publish({ key, phase: 'checking' })
    try {
      normalizeSpeechInput({ document }, MAX_SPOKEN_CHARS)
      const modules = await loadModules()
      const choice = await documentVoice(modules, document)
      if (run !== current) return
      if (choice.voice) {
        await speak(current, choice.voice, modules)
      } else {
        endRun()
        offerSetup(key, choice)
      }
    } catch (error) {
      failRun(current, error, 'The voices on this device could not be checked.')
    }
  }

  /** Read with a voice that is already here (setup's `fallback`). */
  async function readWith({ key, document, voice }) {
    const current = startRun(key, document)
    if (!current) return
    publish({ key, phase: 'loading', voice, percent: 0 })
    try {
      const modules = await loadModules()
      if (run === current) await speak(current, voice, modules)
    } catch (error) {
      failRun(current, error, 'This reply could not be read aloud.')
    }
  }

  /** Download a voice with its language, then read the waiting reply.
   *  `appId` is the installed Voice app, which owns voice downloads. */
  async function downloadAndListen({ key, document, voice, appId }) {
    if (download) return
    const current = startRun(key, document)
    if (!current) return
    const job = { key, document, voice, percent: 0, abort: new AbortController() }
    download = job
    publish({ key, phase: 'downloading', voice, percent: 0 })
    let modules = null
    let failure = null
    try {
      modules = await loadModules()
      await modules.installSpeechModel(voice.id, {
        appId,
        declaration: { limits: modules.limits },
        signal: job.abort.signal,
        onProgress({ downloadedBytes = 0, totalBytes = 0 } = {}) {
          const percent = totalBytes ? Math.min(100, Math.floor(downloadedBytes / totalBytes * 100)) : 0
          if (percent === job.percent) return
          job.percent = percent
          if (state.phase === 'downloading') publish({ ...state, percent })
        },
      })
    } catch (error) {
      failure = error || new Error('')
    }
    download = null
    if (run !== current) return
    if (!failure && !mounted.get(job.key)) {
      // The owner has left that chat: the voice is ready for next time.
      endRun()
      publish(IDLE)
      return
    }
    if (!failure) {
      current.key = job.key
      current.document = job.document
      await speak(current, voice, modules)
      return
    }
    endRun()
    const cancelled = job.abort.signal.aborted
    const error = cancelled ? '' : 'The download stopped. Check your connection, then carry on where it left off.'
    try {
      const choice = await documentVoice(modules, job.document)
      if (!run && !download) offerSetup(job.key, choice, { picked: voice.id, error })
    } catch {
      if (!run && !download) publish({ key: job.key, phase: 'error', error: error || 'The download was cancelled.' })
    }
  }

  function cancelDownload() {
    download?.abort.abort()
  }

  async function togglePause() {
    const current = run
    if (!current || !SPEAKING.has(state.phase)) return
    if (state.phase === 'playing') {
      await current.context.suspend()
      if (run === current) publish({ ...state, phase: 'paused' })
    } else if (state.phase === 'paused') {
      await current.context.resume()
      if (run === current) publish({ ...state, phase: 'playing' })
    }
  }

  /** Stop reading, or close setup. A download keeps going (cancelDownload). */
  function stop() {
    if (download) return
    endRun()
    publish(IDLE)
  }

  /** A block showing `key` is on the page. Speech stops once none is, because
   *  nothing would be left to stop it with; a re-render that swaps the block
   *  in place does not count. */
  function attach(key) {
    mounted.set(key, (mounted.get(key) || 0) + 1)
    return () => {
      const left = mounted.get(key) - 1
      if (left) mounted.set(key, left)
      else mounted.delete(key)
      setTimeout(() => { if (!mounted.has(key) && state.key === key) stop() })
    }
  }

  return {
    attach, cancelDownload, downloadAndListen, listen, readWith, stop, togglePause,
    snapshot: () => state,
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}

export const spokenReplyPlayer = createSpokenReplyPlayer()
