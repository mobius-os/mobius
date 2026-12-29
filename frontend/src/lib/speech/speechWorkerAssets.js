// How a speech worker receives a model it is streamed: a manifest of exact
// asset sizes first, then each verified chunk in order. A model is never held
// twice while it opens.

export const MAX_ASSET_BYTES = 256 * 1024 * 1024

function invalidManifest() {
  return new Error('The speech model manifest is invalid.')
}

/**
 * The asset sizes `value` names, if it names exactly one of the accepted
 * layouts. Each layout is a list of asset ids; anything else is refused before
 * a byte is allocated.
 */
export function reviewedAssetBytes(value, layouts) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw invalidManifest()
  const ids = Object.keys(value).sort()
  const layout = layouts.find((candidate) => (
    candidate.length === ids.length && [...candidate].sort().every((id, index) => id === ids[index])
  ))
  if (!layout) throw invalidManifest()
  const result = {}
  for (const id of layout) {
    const bytes = value[id]
    if (!Number.isSafeInteger(bytes) || bytes < 1 || bytes > MAX_ASSET_BYTES) throw invalidManifest()
    result[id] = bytes
  }
  return Object.freeze(result)
}

/**
 * Fills each asset's final buffer as its chunks arrive. `openSink(id, bytes)`
 * may return an object whose `write(bytes)` takes the chunks instead, for the
 * asset that is unpacked into the engine's own memory; every other asset gets a
 * plain Uint8Array.
 */
export class StreamedAssets {
  constructor(expectedBytes, openSink = () => null) {
    this.expected = expectedBytes
    this.openSink = openSink
    this.pending = new Map()
    this.completed = new Map()
  }

  accept({ assetId, offset: rawOffset, bytes: buffer }) {
    const expected = this.expected?.[assetId]
    if (!expected || !(buffer instanceof ArrayBuffer)) {
      throw new Error('The speech cache returned an invalid chunk.')
    }
    let state = this.pending.get(assetId)
    if (!state) {
      if (this.completed.has(assetId)) throw new Error(`The ${assetId} speech asset arrived twice.`)
      const sink = this.openSink(assetId, expected)
      state = { sink, bytes: sink ? null : new Uint8Array(expected), received: 0 }
    }
    const offset = Number(rawOffset)
    const bytes = new Uint8Array(buffer)
    if (!Number.isSafeInteger(offset) || offset !== state.received) {
      throw new Error(`The ${assetId} speech chunks arrived out of order.`)
    }
    if (offset + bytes.byteLength > expected) {
      throw new Error(`The ${assetId} speech asset is larger than expected.`)
    }
    if (state.sink) state.sink.write(bytes)
    else state.bytes.set(bytes, offset)
    state.received += bytes.byteLength
    if (state.received === expected) {
      this.pending.delete(assetId)
      this.completed.set(assetId, state.sink || state.bytes)
    } else this.pending.set(assetId, state)
  }

  /** Whether every id in `required` arrived whole and nothing is half-sent. */
  complete(required) {
    return this.pending.size === 0 && required.every((id) => this.completed.has(id))
  }

  get(id) { return this.completed.get(id) }

  clear() {
    this.pending.clear()
    this.completed.clear()
  }
}
