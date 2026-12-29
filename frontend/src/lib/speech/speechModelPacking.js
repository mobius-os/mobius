// Pocket TTS models and voices are packed for download: the engine reads each
// number as 8, 16 or 32 bits, but they are published with fewer. This turns a
// packed file back into the exact GGUF or safetensors file the engine reads,
// one verified chunk at a time, so neither the download nor the saved copy ever
// holds the larger file.
//
// A packed file is `MPK1`, the header's length (u32, little endian), a JSON
// header, then the payload. `header.bytes` is the size of the unpacked file and
// `header.parts` lists `[kind, count]` in the order they fill it:
//   raw  `count` bytes, copied.
//   q4…q6  `count` blocks of 32 weights: an f16 scale, then 32 codes of that
//        many bits. Each becomes a Q8_0 block with the codes shifted up, which
//        is exact because the packer already divided the scale to match.
//   b8   `count` blocks of 32 weights: an f16 scale, then 32 signed bytes. Each
//        becomes 32 bf16 numbers.
//   f8   the same block, for a voice: each becomes 32 float32 numbers.
// scripts/pack-speech-model.py writes these files.

const MAGIC = 0x314b504d // 'MPK1'
const MAX_HEADER_BYTES = 256 * 1024
const BLOCK = 32
const KINDS = Object.freeze({
  q4: { from: 18, to: 34, bits: 4 },
  q5: { from: 22, to: 34, bits: 5 },
  q6: { from: 26, to: 34, bits: 6 },
  b8: { from: 34, to: 64 },
  f8: { from: 34, to: 128 },
})

const invalid = () => new Error('The saved speech model could not be unpacked.')

/** The number a float16's 16 bits stand for. */
export function halfToNumber(half) {
  const sign = half & 0x8000 ? -1 : 1
  const exponent = (half >> 10) & 0x1f
  const fraction = half & 0x3ff
  if (exponent === 0) return sign * fraction * 2 ** -24
  if (exponent === 31) throw invalid()
  return sign * (1 + fraction / 1024) * 2 ** (exponent - 15)
}

const floatView = new Float32Array(1)
const floatBits = new Uint32Array(floatView.buffer)
/** bf16 is the top half of a float32, rounded to nearest, ties to even. */
function toBf16(value) {
  floatView[0] = value
  const bits = floatBits[0]
  return (bits + 0x7fff + ((bits >>> 16) & 1)) >>> 16
}

function expandCodes(source, at, target, to, count, bits) {
  const offset = 1 << (bits - 1)
  const mask = (1 << bits) - 1
  const shift = 8 - bits
  for (let block = 0; block < count; block += 1) {
    target[to] = source[at]
    target[to + 1] = source[at + 1]
    at += 2
    to += 2
    let held = 0
    let have = 0
    for (let index = 0; index < BLOCK; index += 1) {
      if (have < bits) { held |= source[at] << have; at += 1; have += 8 }
      target[to] = ((held & mask) - offset) << shift
      held >>>= bits
      have -= bits
      to += 1
    }
  }
}

function expandFloats(source, at, target, to, count) {
  for (let block = 0; block < count; block += 1) {
    const scale = halfToNumber(source[at] | (source[at + 1] << 8))
    at += 2
    for (let index = 0; index < BLOCK; index += 1) {
      const half = toBf16(((source[at] << 24) >> 24) * scale)
      target[to] = half & 0xff
      target[to + 1] = half >>> 8
      at += 1
      to += 2
    }
  }
}

function expandFullFloats(source, at, target, to, count) {
  const out = new DataView(target.buffer, target.byteOffset + to, count * BLOCK * 4)
  let next = 0
  for (let block = 0; block < count; block += 1) {
    const scale = halfToNumber(source[at] | (source[at + 1] << 8))
    at += 2
    for (let index = 0; index < BLOCK; index += 1) {
      out.setFloat32(next, ((source[at] << 24) >> 24) * scale, true)
      at += 1
      next += 4
    }
  }
}

function readHeader(bytes, maxBytes) {
  let header
  try { header = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) } catch { throw invalid() }
  const { bytes: total, parts } = header || {}
  if (!Number.isSafeInteger(total) || total < 1 || total > maxBytes || !Array.isArray(parts)) throw invalid()
  let sum = 0
  for (const [kind, count] of parts) {
    if ((kind !== 'raw' && !Object.hasOwn(KINDS, kind)) || !Number.isSafeInteger(count) || count < 1) throw invalid()
    sum += kind === 'raw' ? count : count * KINDS[kind].to
  }
  if (sum !== total) throw invalid()
  return { total, parts }
}

/**
 * Receives a model's bytes in order and writes the file the engine reads into
 * the memory `allocate(bytes)` reserves. A file that is not packed is copied
 * as it is. `expected` is the number of bytes that will be written here.
 */
export class ModelUnpacker {
  constructor(expected, allocate, { maxBytes }) {
    this.expected = expected
    this.allocate = allocate
    this.maxBytes = maxBytes
    this.received = 0
    this.allocation = null
    this.held = new Uint8Array(0)
    this.parts = null
    this.part = 0
    this.done = 0
    this.written = 0
  }

  write(input) {
    this.received += input.byteLength
    let bytes = input
    if (this.held.byteLength) {
      bytes = new Uint8Array(this.held.byteLength + input.byteLength)
      bytes.set(this.held)
      bytes.set(input, this.held.byteLength)
    }
    const last = this.received === this.expected
    let at = 0
    if (!this.parts) {
      if (bytes.byteLength < 8 && !last) { this.held = bytes.slice(); return }
      const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
      if (bytes.byteLength >= 8 && view.getUint32(0, true) === MAGIC) {
        const length = view.getUint32(4, true)
        if (length > MAX_HEADER_BYTES) throw invalid()
        if (bytes.byteLength < 8 + length) {
          if (last) throw invalid()
          this.held = bytes.slice()
          return
        }
        const header = readHeader(bytes.subarray(8, 8 + length), this.maxBytes)
        this.parts = header.parts
        this.allocation = this.allocate(header.total)
        at = 8 + length
      } else {
        this.parts = [['raw', this.expected]]
        this.allocation = this.allocate(this.expected)
      }
    }
    // Read once per chunk: growing Wasm memory detaches an earlier view, and
    // nothing below allocates there.
    const target = this.allocation.bytes
    while (at < bytes.byteLength) {
      if (this.part >= this.parts.length) throw invalid()
      const [name, total] = this.parts[this.part]
      const kind = KINDS[name]
      const size = kind ? kind.from : 1
      const count = Math.min(total - this.done, Math.floor((bytes.byteLength - at) / size))
      if (count === 0) break
      if (!kind) target.set(bytes.subarray(at, at + count), this.written)
      else if (kind.bits) expandCodes(bytes, at, target, this.written, count, kind.bits)
      else if (name === 'f8') expandFullFloats(bytes, at, target, this.written, count)
      else expandFloats(bytes, at, target, this.written, count)
      at += count * size
      this.written += count * (kind ? kind.to : 1)
      this.done += count
      if (this.done === total) { this.part += 1; this.done = 0 }
    }
    this.held = bytes.slice(at)
    if (last && (this.held.byteLength || this.part !== this.parts.length)) throw invalid()
  }
}

/** A whole packed file unpacked at once; one that is not packed comes back as it is. */
export function unpacked(bytes, { maxBytes }) {
  const unpacker = new ModelUnpacker(bytes.byteLength, (size) => ({ bytes: new Uint8Array(size) }), { maxBytes })
  unpacker.write(bytes)
  return unpacker.allocation.bytes
}
