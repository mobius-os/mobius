/* What a formatted Markdown page does once it is on screen, wherever Möbius
   shows one: it loads its pictures, and `#section` links scroll to their place. */
import { useLayoutEffect, useRef } from 'react'
import { pictureUrl } from '../../lib/workspaceFileReader.js'
import { isPlainLeftClick } from '../ChatView/internalLink.js'
import { headingSlug } from './fileDocument.js'
import { revealInScroller } from './fileScroll.js'
import '../ChatView/markdown/codeColors.css'
import './fileDocument.css'

/** Shows the pictures a document takes from its own files. One that cannot
 *  load, such as a web badge the shell may not fetch, reads as its description. */
function useDocumentPictures(contentRef, html, readPicture) {
  const addressOf = useRef(null)
  // Each picture is read once while the document is open: beside an editor the
  // page is rebuilt with every key typed.
  useLayoutEffect(() => {
    const controller = new AbortController()
    const addresses = new Map()
    addressOf.current = file => {
      if (!addresses.has(file)) {
        addresses.set(file, readPicture(file, controller.signal).then(picture => {
          if (!picture) throw new Error('not a picture')
          return pictureUrl(picture)
        }))
      }
      return addresses.get(file)
    }
    return () => {
      controller.abort()
      for (const address of addresses.values()) address.then(URL.revokeObjectURL, () => {})
    }
  }, [readPicture])
  useLayoutEffect(() => {
    const root = contentRef.current
    if (!root) return undefined
    let active = true
    const describe = image => image.replaceWith(image.alt)
    const failed = event => { if (event.target.tagName === 'IMG') describe(event.target) }
    root.addEventListener('error', failed, true)
    for (const image of root.querySelectorAll('img[data-file-path]')) {
      addressOf.current(image.dataset.filePath).then(
        address => { if (active) image.src = address },
        () => { if (active) describe(image) },
      )
    }
    return () => { active = false; root.removeEventListener('error', failed, true) }
  }, [contentRef, html, readPicture])
}

/**
 * `html` is what fileDocumentHtml made, shown inside `contentRef`;
 * `readPicture(file, signal)` resolves to what pictureUrl takes, or null.
 * Returns `openSection(event)`: follows a click on a `#section` link, and says
 * whether it was one.
 */
export function useFileDocument({ contentRef, scrollerRef, html, readPicture }) {
  useDocumentPictures(contentRef, html, readPicture)
  return event => {
    const href = event.target.closest?.('a[href]')?.getAttribute('href')
    if (!href?.startsWith('#') || !isPlainLeftClick(event)) return false
    event.preventDefault()
    let name = href.slice(1)
    try { name = decodeURIComponent(name) } catch { /* used as written */ }
    const content = contentRef.current
    const place = [...content.querySelectorAll('[data-section]')].find(item => item.dataset.section === name)
      || [...content.querySelectorAll('h1, h2, h3, h4, h5, h6')]
        .find(item => headingSlug(item.textContent) === name.toLowerCase())
    if (place) revealInScroller(scrollerRef.current, place, { always: true })
    return true
  }
}
