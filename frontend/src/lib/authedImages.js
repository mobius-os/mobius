/* Owner-authenticated images (account photos) in the shared query cache. queryClient.js saves the connected accounts' photos, so Settings shows them on its first render after a reload. */
import { apiFetch } from '../api/client.js'

const ROOT = 'authed-image'
const FRESH_MS = 60 * 60_000

// Bytes rather than a Blob: Safari can fail to store or read back a Blob in
// IndexedDB, and one failing entry loses the whole saved cache.
// 'no-cache': every account's photo has the same address, so the browser's own
// copy may be another account's, or an older photo.
async function readImage(path) {
  const response = await apiFetch(path, { timeoutMs: 15_000, cache: 'no-cache' })
  const blob = response.ok ? await response.blob() : null
  if (!blob?.type.startsWith('image/')) throw new Error('no image')
  return { type: blob.type, bytes: await blob.arrayBuffer() }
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
 * keep the same address. Mounted readers fetch it again at once.
 */
export function forgetAuthedImage(queryClient, path) {
  void queryClient.resetQueries({ queryKey: [ROOT, path] })
}
