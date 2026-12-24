/* Identifies an original Möbius data file without making it a public URL. */

export function workspaceFilePath(path) {
  if (typeof path !== 'string' || !path.startsWith('/data/') || path.length > 4096
    || /[\u0000-\u001f\u007f\\]/u.test(path)) return null
  return path.slice('/data/'.length).split('/').every(part => part && part !== '.' && part !== '..')
    ? path : null
}

/**
 * A file named in prose, optionally at a line (`/data/app.js:12`, or a range or
 * column after it). Patterns and placeholders (`/data/apps/<id>/*.js`) describe
 * files rather than naming one, so they are not references.
 */
export function workspaceFileReference(text) {
  const [, named, line] = /^(.*?)(?::(\d+)(?:[-:]\d+)*)?$/su.exec(String(text)) || []
  const path = workspaceFilePath(named)
  if (!path || /[*<>{}|]/u.test(path)) return null
  return { path, line: Number(line) || null }
}

export function workspaceFileHref(path, line = null) {
  return `/shell/?${new URLSearchParams({ file: path, ...(line ? { line } : {}) })}`
}

export function workspaceFileLink(url) {
  if (!/^\/shell\/?$/.test(url.pathname)) return null
  const files = url.searchParams.getAll('file')
  // Don't steal another shell destination. Unrelated parameters, such as a
  // cache-buster on a cold launch, do not change which file the link names.
  if (files.length !== 1 || ['app', 'chat', 'project', 'projects', 'result', 'settings']
    .some(key => url.searchParams.has(key))) return null
  return workspaceFilePath(files[0])
}

/** The line a file link asks for, or null. */
export function workspaceFileLine(url) {
  const line = Number(url.searchParams.get('line'))
  return Number.isSafeInteger(line) && line > 0 ? line : null
}

export function workspaceFileName(path) {
  return path.slice(path.lastIndexOf('/') + 1)
}

/** The file a link inside another file points at: relative to that file's
 *  folder, or an absolute /data path. Null for web addresses and anything
 *  that leaves /data. */
export function resolveWorkspaceFile(fromPath, href) {
  if (!href || /^(?:[a-z][a-z\d+.-]*:|\/\/|#|\?)/iu.test(href)) return null
  let target
  try { target = decodeURIComponent(href.replace(/[?#].*$/su, '')) } catch { return null }
  const parts = target.startsWith('/') ? [] : fromPath.split('/').slice(1, -1)
  for (const part of target.split('/')) {
    if (part === '..') { if (!parts.pop()) return null }
    else if (part && part !== '.') parts.push(part)
  }
  return workspaceFilePath(`/${parts.join('/')}`)
}

const KINDS = {
  document: ['md', 'markdown', 'txt', 'tex', 'doc', 'docx', 'rtf'],
  image: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'avif', 'bmp', 'svg', 'ico'],
  pdf: ['pdf'],
}

export function fileExtension(path) {
  const name = workspaceFileName(path)
  const dot = name.lastIndexOf('.')
  return dot < 0 ? '' : name.slice(dot + 1).toLowerCase()
}

/** Which family a file belongs to by its name: document, image, pdf or code. */
export function fileKind(path) {
  const extension = fileExtension(path)
  return Object.keys(KINDS).find(kind => KINDS[kind].includes(extension)) || 'code'
}

/** Whether a path's last part is recognisably a file. `/data/apps` may be a
 *  folder, and its short name alone would not say which one. */
export function looksLikeFile(path) {
  return /\.[a-z\d]{1,10}$/iu.test(path) || /\/(?:Dockerfile|Makefile|LICENSE|README)$/u.test(path)
}
