/* What the full-size viewer decides about its pictures. Only the viewer imports
 * this, so it downloads with the first opened picture and not with the chat. */
import { workspaceFileName } from '../../../lib/workspaceFile.js'

export function gallerySwipeTarget({ deltaX, deltaY, index, items = [] }) {
  if (Math.abs(deltaX) < 48 || Math.abs(deltaX) <= Math.abs(deltaY) * 1.2) {
    return null
  }
  const nextIndex = deltaX > 0 ? index - 1 : index + 1
  if (nextIndex < 0 || nextIndex >= items.length || !items[nextIndex]?.src) {
    return null
  }
  return nextIndex
}

/** Whether an address was made in this browser and so holds the picture itself.
 * The page's policy refuses to fetch one, and it carries no file name. */
export function isLocalImageSrc(src) {
  return /^(?:blob|data):/.test(src)
}

/** What a saved picture is called. A picture shown from its file has that name.
 * Any other local address is named by its label: for an attached or viewed
 * picture that is the file's own name. */
export function imageDownloadName({ src, alt, reference }, origin) {
  if (reference?.kind === 'file') return workspaceFileName(reference.src)
  const name = isLocalImageSrc(src) ? alt : new URL(src, origin).pathname.split('/').pop()
  return name || 'image.png'
}
