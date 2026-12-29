import { test } from 'node:test'
import assert from 'node:assert/strict'

import { ModelUnpacker, unpacked } from '../speech/speechModelPacking.js'

const LIMIT = 4096
const allocate = (bytes) => ({ bytes: new Uint8Array(bytes) })

function packed(header, payload) {
  const text = new TextEncoder().encode(JSON.stringify(header))
  const file = new Uint8Array(8 + text.length + payload.length)
  file.set(new TextEncoder().encode('MPK1'))
  new DataView(file.buffer).setUint32(4, text.length, true)
  file.set(text, 8)
  file.set(payload, 8 + text.length)
  return file
}

function unpack(file, size = file.length, reserve = allocate) {
  const unpacker = new ModelUnpacker(file.length, reserve, { maxBytes: LIMIT })
  for (let at = 0; at < file.length; at += size) unpacker.write(file.slice(at, at + size))
  return unpacker.allocation.bytes
}

// Codes -16…15 as 5-bit numbers, low bits first, behind a scale of 1.0 (f16).
function fiveBitBlock() {
  const block = new Uint8Array(22)
  block.set([0x00, 0x3c])
  for (let index = 0; index < 32; index += 1) {
    for (let bit = 0; bit < 5; bit += 1) {
      if ((index >> bit) & 1) block[2 + ((index * 5 + bit) >> 3)] |= 1 << ((index * 5 + bit) & 7)
    }
  }
  return block
}

// Codes -16…15 as signed bytes behind a scale of 0.5 (f16).
function floatBlock() {
  return new Uint8Array([0x00, 0x38, ...Array.from({ length: 32 }, (_, index) => (index - 16) & 0xff)])
}

test('a packed model unpacks to the same bytes however its download is cut', () => {
  const file = packed(
    { bytes: 3 + 34 + 64 + 2, parts: [['raw', 3], ['q5', 1], ['b8', 1], ['raw', 2]] },
    new Uint8Array([7, 8, 9, ...fiveBitBlock(), ...floatBlock(), 5, 6]),
  )
  const whole = unpack(file)
  assert.deepEqual([...whole.subarray(0, 5)], [7, 8, 9, 0x00, 0x3c])
  // The engine's 8-bit block holds the same codes shifted up three bits.
  assert.deepEqual([...new Int8Array(whole.slice(5, 37).buffer)], Array.from({ length: 32 }, (_, i) => (i - 16) * 8))
  // bf16 is the top half of a float32: -8.0 is 0xc100 and 7.5 is 0x40f0.
  const floats = new DataView(whole.buffer, 37, 64)
  assert.equal(floats.getUint16(0, true), 0xc100)
  assert.equal(floats.getUint16(62, true), 0x40f0)
  assert.deepEqual([...whole.subarray(101)], [5, 6])
  for (const size of [1, 2, 7, 23, 50]) assert.deepEqual(unpack(file, size), whole, `${size}-byte pieces`)
})

test('a packed voice unpacks at once to full floats, and an unpacked one is kept', () => {
  const voice = unpacked(packed({ bytes: 1 + 128, parts: [['raw', 1], ['f8', 1]] }, new Uint8Array([9, ...floatBlock()])), { maxBytes: LIMIT })
  assert.equal(voice[0], 9)
  const floats = new DataView(voice.buffer, 1)
  assert.deepEqual(Array.from({ length: 32 }, (_, i) => floats.getFloat32(i * 4, true)), Array.from({ length: 32 }, (_, i) => (i - 16) / 2))
  const plain = new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8, 9])
  assert.deepEqual(unpacked(plain, { maxBytes: LIMIT }), plain)
})

test('a model that is not packed is copied as it is', () => {
  const gguf = new Uint8Array([...new TextEncoder().encode('GGUF'), 1, 2, 3, 4, 5, 6])
  assert.deepEqual(unpack(gguf), gguf)
  assert.deepEqual(unpack(gguf, 3), gguf)
})

test('a damaged or oversized packed model is refused before memory is reserved', () => {
  const reserved = []
  const reserve = (bytes) => { reserved.push(bytes); return allocate(bytes) }
  for (const header of [
    { bytes: 4, parts: [['raw', 3]] },
    { bytes: LIMIT + 1, parts: [['raw', LIMIT + 1]] },
    { bytes: 3, parts: [['toString', 3]] },
    { bytes: 3, parts: 'raw' },
  ]) assert.throws(() => unpack(packed(header, new Uint8Array(3)), undefined, reserve), /could not be unpacked/)
  assert.deepEqual(reserved, [])
  const header = { bytes: 3, parts: [['raw', 3]] }
  assert.throws(() => unpack(packed(header, new Uint8Array(2))), /could not be unpacked/)
  assert.throws(() => unpack(packed(header, new Uint8Array(4))), /could not be unpacked/)
})
