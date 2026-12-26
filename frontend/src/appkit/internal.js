/* Small helpers the @mobius/ui components share: class joining and the
   stylesheet injection. Not part of the public API. */
import { KIT_CSS } from './styles.js'

export const VERSION = '1.1.0'

export function cx(...parts) {
  return parts.filter(Boolean).join(' ')
}

/* One <style id="mobius-ui"> per document, before the app's own styles so
   an app rule of equal weight still wins by coming later. */
export function ensureStyles(doc = typeof document === 'undefined' ? null : document) {
  if (!doc) return
  const existing = doc.getElementById('mobius-ui')
  // Same text, nothing to do; a newer kit in a frame that stayed open (live
  // swap after an apply) replaces the older rules in place.
  if (existing && existing.textContent === KIT_CSS) return
  const style = existing || doc.createElement('style')
  style.id = 'mobius-ui'
  style.dataset.version = VERSION
  style.textContent = KIT_CSS
  if (!existing) {
    const first = doc.head.querySelector('style:not(#mobius-theme), link[rel="stylesheet"]')
    doc.head.insertBefore(style, first ? first : null)
  }
}
