import { halfToNumber } from '../speechModelPacking.js'

// A voice print is what a recording becomes: 12.5 rows of 32 numbers a second,
// the same for every language. Each language turns it into the prompt its model
// continues with two things of its own, held together in one small download:
// for each language in turn, 33 rows of 1024 float16 numbers, the prompt's
// first row and then the projection of a print's 32 numbers
// (scripts/pack-speech-model.py --prompts).

export const VOICE_SAMPLE_RATE = 24_000
/** The samples each row of a print stands for. */
export const FRAME_SAMPLES = 1_920
const PRINT_WIDTH = 32
const PROMPT_WIDTH = 1_024
const ROWS = PRINT_WIDTH + 1
// Ten seconds at most, as the models were trained with, and two at least.
export const MIN_FRAMES = 25
const MAX_FRAMES = 126

function base64Bytes(value) {
  try { return Uint8Array.from(atob(value), (character) => character.charCodeAt(0)) } catch { return null }
}

/** A print's numbers from the base64 text it is stored as, or null. */
export function readVoicePrint(text) {
  const bytes = typeof text === 'string' ? base64Bytes(text) : null
  const frames = (bytes?.byteLength || 0) / (PRINT_WIDTH * 4)
  if (!Number.isInteger(frames) || frames < MIN_FRAMES || frames > MAX_FRAMES) return null
  const print = new Float32Array(bytes.buffer)
  return print.every((value) => Number.isFinite(value)) ? print : null
}

export function writeVoicePrint(print) {
  const bytes = new Uint8Array(print.buffer, print.byteOffset, print.byteLength)
  return btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join(''))
}

export const voicePrintFrames = (text) => readVoicePrint(text).length / PRINT_WIDTH

function voiceHeader(frames) {
  const shape = [frames + 1, PROMPT_WIDTH]
  const text = JSON.stringify({ emb: { dtype: 'F32', shape, data_offsets: [0, (frames + 1) * PROMPT_WIDTH * 4] } })
  return new TextEncoder().encode(text.padEnd(Math.ceil(text.length / 8) * 8))
}

/** The size of the voice file `copiedVoiceFile` makes from a print that long. */
export function copiedVoiceBytes(frames) {
  return 8 + voiceHeader(frames).byteLength + (frames + 1) * PROMPT_WIDTH * 4
}

function halves(bytes, from, count) {
  const view = new DataView(bytes.buffer, bytes.byteOffset + from * 2, count * 2)
  return Float32Array.from({ length: count }, (_, index) => halfToNumber(view.getUint16(index * 2, true)))
}

/** The safetensors voice file the engine reads, for one language's model. */
export function copiedVoiceFile(print, prompts, language) {
  const row = halves(prompts, language * ROWS * PROMPT_WIDTH, ROWS * PROMPT_WIDTH)
  const frames = print.length / PRINT_WIDTH
  const header = voiceHeader(frames)
  const file = new Uint8Array(copiedVoiceBytes(frames))
  new DataView(file.buffer).setBigUint64(0, BigInt(header.byteLength), true)
  file.set(header, 8)
  const prompt = new Float32Array(file.buffer, 8 + header.byteLength)
  prompt.set(row.subarray(0, PROMPT_WIDTH))
  for (let frame = 0; frame < frames; frame += 1) {
    const at = (frame + 1) * PROMPT_WIDTH
    for (let input = 0; input < PRINT_WIDTH; input += 1) {
      const value = print[frame * PRINT_WIDTH + input]
      const from = (input + 1) * PROMPT_WIDTH
      for (let output = 0; output < PROMPT_WIDTH; output += 1) prompt[at + output] += value * row[from + output]
    }
  }
  return file
}
