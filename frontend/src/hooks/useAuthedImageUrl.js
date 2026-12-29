/* An owner-authenticated image (lib/authedImages.js) as a stable object URL, so reopening Settings never blinks. */
import { useQuery } from '@tanstack/react-query'
import { authedImageOptions } from '../lib/authedImages.js'

// One object URL per image for the life of the page. Remounts, and every
// component showing the same image, reuse it synchronously instead of minting
// a new URL a frame later. Avatars are a few kilobytes and change rarely, so a
// URL left behind when one changes costs nothing worth revoking it for.
const objectUrls = new WeakMap()

function objectUrlFor(image) {
  let url = objectUrls.get(image)
  if (!url) {
    url = URL.createObjectURL(new Blob([image.bytes], { type: image.type }))
    objectUrls.set(image, url)
  }
  return url
}

/**
 * `{ url, status }` for an owner-authenticated image route (relative to /api,
 * e.g. '/identity/avatar'). `key` names what the image is (an account, or a
 * fingerprint of its avatar address);
 * an empty key or path means no image. `status` is 'loading' until the first
 * read settles, then 'ready' with a url or 'none' when there is no image, so
 * callers can show a quiet placeholder rather than swapping artwork in.
 */
export default function useAuthedImageUrl(path, key) {
  const { data, isPending } = useQuery(authedImageOptions(path, key))
  if (!path || !key) return { url: null, status: 'none' }
  if (data) return { url: objectUrlFor(data), status: 'ready' }
  return { url: null, status: isPending ? 'loading' : 'none' }
}
