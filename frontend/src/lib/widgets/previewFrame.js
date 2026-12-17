/* The chat preview of a home-screen widget runs in its own document,
   backend/app/widgets/preview-frame.html, served with its own policy: an opaque
   sandbox with no network, where the shared runtime may compile the widget's
   script in a Worker. (A srcdoc frame would inherit the shell's policy, which
   rightly forbids that.) The parent sends the spec and the widget's box by
   postMessage; the message protocol is documented in that file. */

// Preview sizes in CSS pixels, close to a phone launcher's cells.
export const WIDGET_PREVIEW_SIZES = Object.freeze({
  small: Object.freeze({ width: 158, height: 158 }),
  medium: Object.freeze({ width: 338, height: 158 }),
  large: Object.freeze({ width: 338, height: 338 }),
})
export const WIDGET_SIZE_ORDER = Object.freeze(['small', 'medium', 'large'])
// A status line under the widget, plus breathing room.
export const WIDGET_FRAME_CHROME = 40

/** The frame document's address: the server serves it with its own sandbox policy. */
export const WIDGET_FRAME_PATH = '/api/widgets/frame.html'

/** The size a preview opens at: medium when the widget has it, else the first it has. */
export function defaultWidgetSize(spec) {
  const sizes = WIDGET_SIZE_ORDER.filter(size => spec?.layouts?.[size])
  return sizes.includes('medium') ? 'medium' : sizes[0] || 'medium'
}

/**
 * Where a widget's `open` action goes: a workspace address on [origin], or null.
 * The frame's message can't be fully trusted (a script can reach its Worker's
 * global), so anything that leaves the origin, like `//host`, is refused.
 */
export function widgetOpenUrl(path, origin) {
  if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) return null
  let url
  try { url = new URL(path, origin) } catch { return null }
  return url.origin === origin ? url : null
}
