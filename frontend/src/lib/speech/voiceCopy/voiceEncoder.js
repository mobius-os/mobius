import { KERNELS_WASM } from './kernels.js'
import { FRAME_SAMPLES as FRAME } from './voicePrint.js'

// Kyutai's Mimi encoder: ten seconds of someone speaking become 125 rows of 32
// numbers, which every Pocket TTS language model can continue in that voice.
// All of them share one audio code, so this one encoder serves every language.
//
// The layers follow pocket_tts's `encode_to_latent`; arrays are [time][channel].

const LATENT_WIDTH = 32
const HOP = 120
const FILTERS = 64
const DOWNSAMPLING = Object.freeze([4, 5, 6])
const WIDTH = 512
const HIDDEN = 2_048
const HEADS = 8
const LAYERS = 2
const CONTEXT = 250
const STRIDE = FRAME / HOP
const PANEL = 8
// The convolutions look 440 samples back. Working through a recording one
// second at a time, with 480 samples of what came before, gives the same
// numbers in a fraction of the memory.
const PIECE = 24_000
const LOOK_BACK = 480
// Room in front of every array for a convolution's padding.
const MARGIN = STRIDE * WIDTH

const align = (floats) => Math.ceil(floats / 4) * 4

/** The float32 tensors of a safetensors file, by name. */
export function safetensors(bytes) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  const start = 8 + Number(view.getBigUint64(0, true))
  const header = JSON.parse(new TextDecoder().decode(bytes.subarray(8, start)))
  return Object.fromEntries(Object.entries(header).filter(([name]) => name !== '__metadata__').map(([name, entry]) => {
    if (entry.dtype !== 'F32') throw new Error('The voice encoder is not in the expected format.')
    const [from, to] = entry.data_offsets
    return [name, { shape: entry.shape, values: new Float32Array(bytes.slice(start + from, start + to).buffer) }]
  }))
}

export class VoiceEncoder {
  /** `bytes` is the encoder's safetensors file. */
  static async load(bytes) {
    const wasm = Uint8Array.from(atob(KERNELS_WASM), (character) => character.charCodeAt(0))
    const { instance } = await WebAssembly.instantiate(wasm)
    return new VoiceEncoder(instance.exports, safetensors(bytes))
  }

  constructor(kernels, tensors) {
    this.kernels = kernels
    this.top = kernels.memory.buffer.byteLength / 4
    this.weights = new Map()
    for (const [name, { shape, values }] of Object.entries(tensors)) {
      this.weights.set(name, shape.length > 1 ? this.#panels(shape, values) : this.#copy(values))
    }
    this.base = this.top
  }

  // Memory is handed out in floats, and given back all at once.
  #reserve(floats) {
    const at = this.top
    this.top += align(floats)
    const missing = this.top * 4 - this.kernels.memory.buffer.byteLength
    if (missing > 0) this.kernels.memory.grow(Math.ceil(missing / 65_536))
    return at
  }

  #floats(at, count) { return new Float32Array(this.kernels.memory.buffer, at * 4, count) }

  #copy(values) {
    const at = this.#reserve(values.length)
    this.#floats(at, values.length).set(values)
    return at
  }

  // [output][input][kernel] or [output][input] into the kernels' panels.
  #panels([outputs, inputs, kernel = 1], values) {
    const at = this.#reserve(values.length)
    const panels = this.#floats(at, values.length)
    const depth = inputs * kernel
    for (let output = 0, next = 0; output < outputs; output += 1) {
      const panel = Math.floor(output / PANEL) * PANEL * depth + output % PANEL
      for (let input = 0; input < inputs; input += 1) {
        for (let step = 0; step < kernel; step += 1, next += 1) {
          panels[panel + (step * inputs + input) * PANEL] = values[next]
        }
      }
    }
    return at
  }

  #weight(name) {
    const at = this.weights.get(name)
    if (at === undefined) throw new Error('The voice encoder is incomplete.')
    return at * 4
  }

  /** A causal convolution of the `rows` rows at `input`, which has MARGIN floats before it. */
  #convolve(name, input, rows, { inputs, outputs, kernel, stride = 1, repeatFirst = false, bias = true }) {
    const padding = (kernel - stride) * inputs
    const before = this.#floats(input - padding, padding)
    if (repeatFirst) {
      const first = this.#floats(input, inputs)
      for (let at = 0; at < padding; at += inputs) before.set(first, at)
    } else before.fill(0)
    const steps = rows / stride
    const output = this.#reserve(MARGIN + steps * outputs) + MARGIN
    this.kernels.product(
      output * 4, (input - padding) * 4, steps, stride * inputs, kernel * inputs,
      this.#weight(`${name}.weight`), outputs, bias ? this.#weight(`${name}.bias`) : 0,
    )
    return output
  }

  #elu(input, count) {
    const output = this.#reserve(MARGIN + count) + MARGIN
    this.kernels.elu(output * 4, input * 4, count)
    return output
  }

  #convolutions(samples) {
    const layer = (name) => `mimi.encoder.model.${name}.conv`
    let rows = samples.length
    let width = FILTERS
    const input = this.#reserve(MARGIN + rows) + MARGIN
    this.#floats(input, rows).set(samples)
    let x = this.#convolve(layer(0), input, rows, { inputs: 1, outputs: width, kernel: 7 })
    DOWNSAMPLING.forEach((stride, stage) => {
      const at = 1 + stage * 3
      let y = this.#elu(x, rows * width)
      y = this.#convolve(layer(`${at}.block.1`), y, rows, { inputs: width, outputs: width / 2, kernel: 3 })
      y = this.#elu(y, rows * width / 2)
      y = this.#convolve(layer(`${at}.block.3`), y, rows, { inputs: width / 2, outputs: width, kernel: 1 })
      this.kernels.accumulate(x * 4, y * 4, rows, width, 0)
      x = this.#convolve(layer(at + 2), this.#elu(x, rows * width), rows, {
        inputs: width, outputs: width * 2, kernel: stride * 2, stride,
      })
      rows /= stride
      width *= 2
    })
    return this.#convolve(layer(11), this.#elu(x, rows * width), rows, { inputs: width, outputs: WIDTH, kernel: 3 })
  }

  #transformer(x, rows) {
    const size = WIDTH / HEADS
    const turns = this.#reserve(rows * size)
    const table = this.#floats(turns, rows * size)
    for (let row = 0; row < rows; row += 1) {
      for (let at = 0; at < size; at += 2) {
        const angle = row * Math.exp(at / 2 * -Math.log(10_000) * 2 / size)
        table[row * size + at] = Math.cos(angle)
        table[row * size + at + 1] = Math.sin(angle)
      }
    }
    const scores = this.#reserve(CONTEXT + 4)
    const normal = this.#reserve(rows * WIDTH)
    const update = this.#reserve(rows * WIDTH)
    const wide = this.#reserve(rows * Math.max(HIDDEN, WIDTH * 3))
    const { product, normalize, attend, gelu, accumulate } = this.kernels
    for (let index = 0; index < LAYERS; index += 1) {
      const weight = (name) => this.#weight(`mimi.encoder_transformer.transformer.layers.${index}.${name}`)
      const linear = (output, input, inputs, name, outputs) => (
        product(output * 4, input * 4, rows, inputs, inputs, weight(`${name}.weight`), outputs, 0)
      )
      normalize(normal * 4, x * 4, rows, WIDTH, weight('norm1.weight'), weight('norm1.bias'))
      linear(wide, normal, WIDTH, 'self_attn.in_proj', WIDTH * 3)
      attend(normal * 4, wide * 4, rows, WIDTH, HEADS, CONTEXT, turns * 4, scores * 4)
      linear(update, normal, WIDTH, 'self_attn.out_proj', WIDTH)
      accumulate(x * 4, update * 4, rows, WIDTH, weight('layer_scale_1.scale'))
      normalize(normal * 4, x * 4, rows, WIDTH, weight('norm2.weight'), weight('norm2.bias'))
      linear(wide, normal, WIDTH, 'linear1', HIDDEN)
      gelu(wide * 4, rows * HIDDEN)
      linear(update, wide, HIDDEN, 'linear2', WIDTH)
      accumulate(x * 4, update * 4, rows, WIDTH, weight('layer_scale_2.scale'))
    }
  }

  /** [frames][32] for 24 kHz mono `samples`; `onProgress` gets 0…1. `piece` never changes the result. */
  encode(samples, { onProgress = () => {}, piece: length = PIECE } = {}) {
    const audio = new Float32Array(Math.ceil(samples.length / FRAME) * FRAME)
    audio.set(samples)
    const rows = audio.length / HOP
    this.top = this.base
    const x = this.#reserve(MARGIN + rows * WIDTH) + MARGIN
    const work = this.top
    for (let from = 0; from < audio.length; from += length) {
      const start = Math.max(0, from - LOOK_BACK)
      const piece = audio.subarray(start, from + length)
      const output = this.#convolutions(piece) + (from - start) / HOP * WIDTH
      const count = Math.min(length, audio.length - from) / HOP * WIDTH
      this.#floats(x + from / HOP * WIDTH, count).set(this.#floats(output, count))
      this.top = work
      onProgress(Math.min(1, (from + length) / audio.length) * 0.8)
    }
    this.#transformer(x, rows)
    onProgress(0.98)
    const latents = this.#convolve('mimi.downsample.conv.conv', x, rows, {
      inputs: WIDTH, outputs: LATENT_WIDTH, kernel: STRIDE * 2, stride: STRIDE, repeatFirst: true, bias: false,
    })
    const result = this.#floats(latents, rows / STRIDE * LATENT_WIDTH).slice()
    onProgress(1)
    return result
  }
}
