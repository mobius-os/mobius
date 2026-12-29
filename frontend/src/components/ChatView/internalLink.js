/* Opening an in-shell link from chat content without leaving the workspace. */

import { parseShellDeepLink } from '../../lib/navigationPersistence.js'
import { workspaceFileLine } from '../../lib/workspaceFile.js'

// A modified or non-primary click keeps the browser's own behaviour (new tab,
// new window, save link), so only a plain left click is ever taken over.
export function isPlainLeftClick(event) {
  return event.button === 0
    && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey
}

/**
 * Where in the shell a link leads: the place its address opens on a fresh load,
 * and the line a file link asks for. Null when the shell has no such place.
 */
export function shellLinkTarget(url) {
  const target = parseShellDeepLink(url)
  return target?.view === 'file' ? { ...target, line: workspaceFileLine(url) } : target
}

/**
 * Hands a plain left click on an internal link to the shell's navigator.
 * Anything else follows the link normally: a modified click, an href that
 * cannot be parsed, one on another origin, or one the shell has no place for.
 *
 * @returns {boolean} true when the click was taken over
 */
export function openInternalLink(event, href, onInternalNav) {
  if (!onInternalNav || !href || !isPlainLeftClick(event)) return false
  let url
  try {
    url = new URL(href, window.location.href)
  } catch {
    return false
  }
  // The navigator reads only the path and query, so a link to another site must
  // never be taken over, whoever authored it.
  if (url.origin !== window.location.origin || !shellLinkTarget(url)) return false
  event.preventDefault()
  onInternalNav(url)
  return true
}
