// One definition of where the speech engine's worker and Wasm binary ship,
// shared by the script that builds the worker, the Vite config that keeps it
// out of the precache, the build check that enforces that, and every engine
// host that loads it. Drift between any two of them is a silent production
// break: the worker 404s, and a worker whose script never loads reports a bare
// error event with no message at all.
export const SPEECH_WORKER_PATH = 'speech/phonon-tts-worker.js'
export const SPEECH_WORKER_PATHS = Object.freeze([SPEECH_WORKER_PATH])

// Every load manifest names the runtime that reads its model. `wasm` is the
// binary the worker loads, or its Relaxed-SIMD sibling beside that URL when the
// browser supports it.
export const SPEECH_RUNTIME = Object.freeze({
  id: 'phonon', worker: `/${SPEECH_WORKER_PATH}`, wasm: '/speech/phonon-tts-simd.wasm',
})

/**
 * The runtime a load manifest names. An app keeps the speech code it was
 * compiled with, so its manifest can come from a shell of another generation;
 * one naming any other runtime is refused rather than run on the wrong engine.
 */
export function speechRuntime(id) {
  if (id !== SPEECH_RUNTIME.id) throw new Error('This speech model needs a newer version of Möbius.')
  return SPEECH_RUNTIME
}

// A module using one Relaxed SIMD instruction (phonon-tts simd.js). There is no
// feature list to ask, so `WebAssembly.validate` on it is the only reliable test.
const RELAXED_SIMD_PROBE = new Uint8Array([
  0, 97, 115, 109, 1, 0, 0, 0, 1, 5, 1, 96, 0, 1, 123, 3, 2, 1, 0, 10, 61, 1, 59, 0, 253, 12,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 253, 12, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
  0, 0, 0, 0, 253, 12, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 253, 133, 2, 11,
])
const PHONON_RELAXED_WASM_FILE = 'phonon-tts-relaxed.wasm'

function hasRelaxedSimd() {
  try { return WebAssembly.validate(RELAXED_SIMD_PROBE) } catch { return false }
}

/**
 * The Phonon build this browser can compile, given the absolute URL of its
 * baseline-SIMD binary: the Relaxed-SIMD sibling where the browser has it
 * (not Safari, so no iOS browser), else the baseline one.
 */
export function phononWasmUrl(simdUrl, relaxed = hasRelaxedSimd()) {
  return relaxed ? new URL(PHONON_RELAXED_WASM_FILE, simdUrl).href : new URL(simdUrl).href
}
