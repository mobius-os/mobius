/* Owner-authenticated images (account photos) in the shared query cache. queryClient.js saves the connected accounts' photos, so Settings shows them on its first render after a reload. */
import { apiFetch } from '../api/client.js'

const ROOT = 'authed-image'
const FRESH_MS = 60 * 60_000
// Settings and the first-run guide draw these at 84px or less, but a Möbius
// photo may be 5 MB, and every start waits for the saved cache to be read.
const SMALL_BYTES = 64 * 1024
const MAX_EDGE = 256

// Paths whose image changed on this page: the browser's HTTP cache may still
// hold the old one, so every later read asks the server.
const changedPaths = new Set()

async function shrunk(blob) {
  // A canvas keeps only a GIF's first frame.
  if (blob.size <= SMALL_BYTES || blob.type === 'image/gif') return blob
  try {
    const bitmap = await createImageBitmap(blob)
    const scale = Math.min(1, MAX_EDGE / Math.min(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    bitmap.close()
    const small = await new Promise(resolve => canvas.toBlob(resolve, 'image/webp', 0.85))
    return small && small.size < blob.size ? small : blob
  } catch {
    return blob
  }
}

// Bytes rather than a Blob: Safari can fail to store or read back a Blob in
// IndexedDB, and one failing entry loses the whole saved cache.
async function readImage(path) {
  const cache = changedPaths.has(path) ? 'no-cache' : 'default'
  const response = await apiFetch(path, { timeoutMs: 15_000, cache })
  const blob = response.ok ? await response.blob() : null
  if (!blob?.type.startsWith('image/')) throw new Error('no image')
  const image = await shrunk(blob)
  return { type: image.type, bytes: await image.arrayBuffer() }
}

// An unchanged photo keeps its identity, and with it its object URL.
function sameImageOrNext(current, next) {
  if (current?.type !== next.type || current.bytes.byteLength !== next.bytes.byteLength) return next
  const before = new Uint8Array(current.bytes)
  return new Uint8Array(next.bytes).every((byte, index) => byte === before[index]) ? current : next
}

/**
 * The query for the image at `path` (relative to /api). `key` names what the
 * image is; without one there is nothing to read. A failed read is retried on
 * the next mount, and keeps the image already shown.
 */
export const authedImageOptions = (path, key) => ({
  queryKey: [ROOT, path, key],
  queryFn: () => readImage(path),
  enabled: Boolean(path && key),
  staleTime: FRESH_MS,
  retry: false,
  // Offline settles as a failure, so the caller shows its own artwork.
  networkMode: 'always',
  structuralSharing: sameImageOrNext,
})

/**
 * Drop every image read from `path`, e.g. after uploading a new photo that may
 * keep the same address. Mounted readers fetch it again at once, past the
 * browser's HTTP cache.
 */
export function forgetAuthedImage(queryClient, path) {
  changedPaths.add(path)
  void queryClient.resetQueries({ queryKey: [ROOT, path] })
}
