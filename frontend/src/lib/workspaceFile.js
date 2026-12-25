/* Identifies an original Möbius data file without making it a public URL. */

export function workspaceFilePath(path) {
  if (typeof path !== 'string' || !path.startsWith('/data/') || path.length > 4096
    || /[\u0000-\u001f\u007f\\]/u.test(path)) return null
  return path.slice('/data/'.length).split('/').every(part => part && part !== '.' && part !== '..')
    ? path : null
}

export function workspaceFileHref(path) {
  return `/shell/?${new URLSearchParams({ file: path })}`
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

export function workspaceFileName(path) {
  return path.slice(path.lastIndexOf('/') + 1)
}
