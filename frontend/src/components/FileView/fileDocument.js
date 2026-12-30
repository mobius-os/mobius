/* A Markdown file as a safe, readable page inside the shell's own document.
   The file is untrusted: it may not style the shell, submit anything, or name
   elements, and its links and pictures are resolved against its own folder. */
import DOMPurify from 'dompurify'
import { Marked } from 'marked'
import { highlightFileText } from '../ChatView/markdown/fileHighlight.js'
import { resolveWorkspaceFile } from '../../lib/resolveWorkspaceFile.js'
import { workspaceFileHref } from '../../lib/workspaceFile.js'

const FILE_MARKDOWN = new Marked({ gfm: true, breaks: false })
const SANITIZE = {
  FORBID_TAGS: ['style', 'form', 'button', 'textarea', 'select', 'dialog', 'audio', 'video'],
  FORBID_ATTR: ['style', 'tabindex', 'srcset', 'popover', 'popovertarget'],
  // The data attributes on the page are the ones written below.
  ALLOW_DATA_ATTR: false,
  // Every id and name is taken off below, so none can stand in for one of the
  // shell's own, whatever it says.
  SANITIZE_DOM: false,
  RETURN_DOM: true,
}

/** Where a document's links and pictures lead: `resolve(path, address)` names
 *  the file one means, or null, and `href(file)` is the link to it. */
const WORKSPACE_FILES = { resolve: resolveWorkspaceFile, href: workspaceFileHref }

/** Properties at the top of a note, shown as a block rather than parsed as a
 *  rule followed by a heading. */
export function frontmatterAsCode(text) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/.exec(text)
  if (!match || match[1].includes('```')) return text
  return `\`\`\`yaml\n${match[1]}\n\`\`\`\n\n${text.slice(match[0].length)}`
}

/** The name a `#section` link uses for a heading, as GitHub writes them. */
export function headingSlug(text) {
  return text.trim().toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, '').replace(/\s/g, '-')
}

/** A table wider than a narrow pane scrolls on its own. */
export function scrollWideTables(body) {
  for (const table of body.querySelectorAll('table')) {
    const scroller = body.ownerDocument.createElement('div')
    scroller.className = 'file-document__table'
    table.replaceWith(scroller)
    scroller.append(table)
    if (![...table.querySelectorAll('thead th')].some(cell => cell.textContent.trim())) table.tHead?.remove()
  }
}

export async function fileDocumentHtml(text, path, files = WORKSPACE_FILES) {
  // DOMPurify builds this body in an inert document: nothing loads or runs
  // while links and pictures are being pointed at the right place.
  const body = DOMPurify.sanitize(String(FILE_MARKDOWN.parse(frontmatterAsCode(text)) || ''), SANITIZE)

  // A place the file names itself (`<a id="setup">`), for its `#setup` links.
  for (const place of body.querySelectorAll('[id], [name]')) {
    place.setAttribute('data-section', place.getAttribute('id') || place.getAttribute('name'))
    place.removeAttribute('id')
    place.removeAttribute('name')
  }
  for (const input of body.querySelectorAll('input')) {
    if (input.type === 'checkbox') input.disabled = true
    else input.remove()
  }
  const codeBlocks = [...body.querySelectorAll('pre > code')]
    .map(code => [code, /(?:^|\s)language-([\w-]+)/.exec(code.className)?.[1]])
  for (const element of body.querySelectorAll('[class]')) element.removeAttribute('class')
  for (const [code, language] of codeBlocks) {
    if (language) code.innerHTML = await highlightFileText(code.textContent, language)
  }
  for (const image of body.querySelectorAll('img')) {
    const file = files.resolve(path, image.getAttribute('src'))
    if (file) {
      image.removeAttribute('src')
      image.dataset.filePath = file
    } else {
      image.loading = 'lazy'
      image.referrerPolicy = 'no-referrer'
    }
  }
  for (const link of body.querySelectorAll('a[href]')) {
    const href = link.getAttribute('href')
    if (href.startsWith('#')) continue
    const file = files.resolve(path, href)
    if (file) {
      link.setAttribute('href', files.href(file))
      link.setAttribute('data-file-path', file)
    } else {
      // A /data file the document's own files do not include still opens as one.
      const elsewhere = href.startsWith('/') && resolveWorkspaceFile(path, href)
      if (elsewhere) link.setAttribute('href', workspaceFileHref(elsewhere))
      // Attributes, not properties: on a link inside an inline SVG those are read-only.
      link.setAttribute('target', '_blank')
      link.setAttribute('rel', 'noopener noreferrer')
    }
  }
  scrollWideTables(body)
  return body.innerHTML
}
