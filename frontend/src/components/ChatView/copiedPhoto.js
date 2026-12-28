/* Whether a photo was just copied on this device, for the message box to offer.
 *
 * Chrome's `clipboardchange` event names the kinds of data on the clipboard
 * without handing any of it over. A change made in another app arrives once the
 * page has focus again, if the page was tapped since it loaded or may already
 * read the clipboard. So knowing about a photo asks for nothing; reading it
 * (readCopiedPhotos) is the owner's tap, and the browser's own permission
 * question. A browser without the event never offers. */
import { pastedFiles } from './pasteUpload.js'

/** How long a copy counts as just made. */
export const COPIED_PHOTO_LIFETIME_MS = 3 * 60_000

/** The latest offered copy as a store: its number, or null for none. One
 * clipboard serves every open chat, so using or dismissing it anywhere
 * withdraws it everywhere. */
export function createCopiedPhoto(clipboard, lifetime = COPIED_PHOTO_LIFETIME_MS) {
  const listeners = new Set()
  let offered = null
  let copies = 0
  let expiry
  let watching = false
  const set = value => {
    clearTimeout(expiry)
    if (value === offered) return
    offered = value
    listeners.forEach(listener => listener())
  }
  const forget = () => set(null)
  const onChange = event => {
    if (!Array.from(event.types || []).some(type => type.startsWith('image/'))) return forget()
    copies += 1
    set(copies)
    expiry = setTimeout(forget, lifetime)
    return undefined
  }
  return {
    subscribe(listener) {
      // Kept once started: a photo copied while no chat is open is still new
      // when one opens.
      if (!watching && clipboard && 'onclipboardchange' in clipboard) {
        clipboard.addEventListener('clipboardchange', onChange)
        watching = true
      }
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    current: () => offered,
    forget,
  }
}

export const copiedPhoto = createCopiedPhoto(globalThis.navigator?.clipboard)

/** The clipboard's photos as files. Rejects when the browser refuses. */
export async function readCopiedPhotos(clipboard = navigator.clipboard) {
  const photos = []
  for (const item of await clipboard.read()) {
    const type = item.types.find(name => name.startsWith('image/'))
    if (type) photos.push(new File([await item.getType(type)], '', { type }))
  }
  return pastedFiles({ files: photos })
}

/** Whether the owner's browser settings refuse clipboard reading outright,
 * as opposed to a question they closed and can be asked again. */
export async function clipboardReadingBlocked(permissions = navigator.permissions) {
  try {
    return (await permissions.query({ name: 'clipboard-read' })).state === 'denied'
  } catch {
    return false
  }
}
