import { test } from 'node:test'
import assert from 'node:assert/strict'

import { VoiceEncoder } from '../speech/voiceCopy/voiceEncoder.js'

// Weights of the right shapes and nothing else: the encoder's own are a 10 MB
// download. These tests hold the properties a wrong kernel, padding or seam
// between pieces would break.
function encoderFile() {
  const shapes = {
    'mimi.encoder.model.0.conv.weight': [64, 1, 7],
    'mimi.encoder.model.11.conv.weight': [512, 512, 3],
    'mimi.downsample.conv.conv.weight': [32, 512, 32],
  }
  ;[[1, 64, 8], [4, 128, 10], [7, 256, 12]].forEach(([at, width, kernel]) => {
    shapes[`mimi.encoder.model.${at}.block.1.conv.weight`] = [width / 2, width, 3]
    shapes[`mimi.encoder.model.${at}.block.3.conv.weight`] = [width, width / 2, 1]
    shapes[`mimi.encoder.model.${at + 2}.conv.weight`] = [width * 2, width, kernel]
  })
  for (const name of Object.keys(shapes)) {
    if (name.startsWith('mimi.encoder.')) shapes[name.replace('weight', 'bias')] = [shapes[name][0]]
  }
  for (const layer of [0, 1]) {
    const part = (name, shape) => { shapes[`mimi.encoder_transformer.transformer.layers.${layer}.${name}`] = shape }
    part('self_attn.in_proj.weight', [1_536, 512])
    part('self_attn.out_proj.weight', [512, 512])
    part('linear1.weight', [2_048, 512])
    part('linear2.weight', [512, 2_048])
    for (const name of ['norm1.weight', 'norm1.bias', 'norm2.weight', 'norm2.bias', 'layer_scale_1.scale', 'layer_scale_2.scale']) part(name, [512])
  }
  const header = {}
  let bytes = 0
  for (const [name, shape] of Object.entries(shapes)) {
    const size = shape.reduce((total, side) => total * side, 4)
    header[name] = { dtype: 'F32', shape, data_offsets: [bytes, bytes + size] }
    bytes += size
  }
  const text = new TextEncoder().encode(JSON.stringify(header))
  const file = new Uint8Array(8 + text.length + bytes)
  new DataView(file.buffer).setBigUint64(0, BigInt(text.length), true)
  file.set(text, 8)
  let seed = 1
  const values = Float32Array.from({ length: bytes / 4 }, () => {
    seed = seed * 48_271 % 2_147_483_647
    return (seed / 2_147_483_647 - 0.5) / 8
  })
  file.set(new Uint8Array(values.buffer), 8 + text.length)
  return file
}

test('a voice print is the same however long the recording goes on, and ignores nothing in it', async () => {
  const encoder = await VoiceEncoder.load(encoderFile())
  const recording = Float32Array.from({ length: 60_000 }, (_, index) => Math.sin(index / 9) * Math.sin(index / 4_000))
  const shares = []
  const long = encoder.encode(recording, { onProgress: (share) => shares.push(share) })
  assert.equal(long.length, Math.ceil(60_000 / 1_920) * 32)
  assert.ok(long.every(Number.isFinite))
  assert.equal(shares.at(-1), 1)

  // Every layer only looks back, so a shorter recording gives the same start.
  const short = encoder.encode(recording.subarray(0, 26 * 1_920))
  const scale = Math.hypot(...short) / Math.sqrt(short.length)
  short.forEach((value, index) => assert.ok(Math.abs(value - long[index]) < scale * 1e-3, `${index}`))

  // Cut into pieces or taken whole, the numbers are the same.
  assert.deepEqual(encoder.encode(recording, { piece: recording.length + 1_920 }), long)

  const changed = Float32Array.from(recording)
  changed[30_000] = 1
  const other = encoder.encode(changed)
  const frame = Math.floor(30_000 / 1_920)
  assert.deepEqual(other.subarray(0, frame * 32), long.subarray(0, frame * 32))
  assert.notDeepEqual(other.subarray(frame * 32, (frame + 1) * 32), long.subarray(frame * 32, (frame + 1) * 32))
})
