/* A chat pane's bounded handoff from composer image URLs to sent thumbnails. */
import { createContext } from 'react'

export const SentAttachmentPreviews = createContext(null)

const MAX_BATCHES = 8
const MAX_BYTES = 64 * 1024 * 1024

export function createSentAttachmentPreviews() {
  let batches = new Map()
  const listeners = new Set()

  function publish(next) {
    batches = next
    for (const listener of listeners) listener()
  }

  function dispose(batch) {
    if (!batch?.accepted) return
    for (const file of batch.files) URL.revokeObjectURL(file.objectUrl)
  }

  return {
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    get: cid => batches.get(cid)?.files,
    stage(cid, chips) {
      const files = chips.filter(file => file.status === 'done'
        && file.objectUrl && file.mime_type?.startsWith('image/'))
      const bytes = files.reduce((total, file) => total + file.size, 0)
      if (!files.length || bytes > MAX_BYTES) return
      const next = new Map(batches)
      const retired = []
      if (next.has(cid)) retired.push(next.get(cid))
      next.delete(cid)
      // Until acceptance these are borrowed, not owned: rejection must give
      // the composer back its still-live URLs, without changing the payload.
      next.set(cid, { files, bytes, accepted: false })
      let total = 0
      for (const batch of next.values()) total += batch.bytes
      while (next.size > MAX_BATCHES || total > MAX_BYTES) {
        const [oldest, batch] = next.entries().next().value
        total -= batch.bytes
        next.delete(oldest)
        retired.push(batch)
      }
      publish(next)
      retired.forEach(dispose)
    },
    accept(cid, chips) {
      const batch = batches.get(cid)
      if (!batch) return chips
      batch.accepted = true
      return chips.filter(file => !batch.files.includes(file))
    },
    reject(cid) {
      const batch = batches.get(cid)
      if (!batch || batch.accepted) return
      const next = new Map(batches)
      next.delete(cid)
      publish(next)
    },
    clear() {
      const retired = batches
      publish(new Map())
      retired.forEach(dispose)
    },
  }
}
