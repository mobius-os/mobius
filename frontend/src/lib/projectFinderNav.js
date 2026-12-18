// Path helpers and the filter for the project Finder's file tree.
//
// Folders open in place as a tree, so they are not navigation steps; open
// files are the project's own tabs (ProjectWorkspace), or the one file the
// Finder shows on its own pages (a shared project, an app's source).
//
// Dependency-free (no React, no DOM) so it is unit-testable in node:test.

// The parent directory of a path, '' at the root.
export function parentPath(path) {
  const parts = String(path ?? '').split('/').filter(Boolean)
  parts.pop()
  return parts.join('/')
}

// Join a directory and a child name into a normalized project-relative path.
export function joinPath(dir, name) {
  return [dir, name].map(part => String(part ?? '')).filter(Boolean).join('/')
}

// Every folder above a path, outermost first ('a/b/c.md' -> ['a', 'a/b']).
export function ancestorFolders(path) {
  const parts = String(path ?? '').split('/').filter(Boolean)
  return parts.slice(0, -1).map((_, index) => parts.slice(0, index + 1).join('/'))
}

// The path is the folder itself or something inside it ('srcs' is not in 'src').
export function isAtOrUnder(path, folder) {
  return path === folder || path.startsWith(`${folder}/`)
}

// The folders that hold files, from the project's file index (which lists
// files only, so an empty folder is not among them), sorted.
export function foldersOfFiles(files) {
  const folders = new Set((files ?? []).flatMap(file => ancestorFolders(file.path)))
  return [...folders].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }))
}

// A typed destination folder as a project path: '/' or nothing is the top level ('').
export function typedFolder(text) {
  return String(text ?? '').trim().replace(/^\/+|\/+$/g, '')
}

// The places Move… offers `entry` for what is typed: the top level ('') and
// the known folders containing the text, the one typed in full first so the
// limit never hides it. Never where the entry already is, nor (for a folder)
// itself or anything inside it.
export function moveChoices(folders, entry, typed, limit = 8) {
  const needle = typedFolder(typed).toLowerCase()
  const from = parentPath(entry.path)
  const typedInFull = folder => folder.toLowerCase() === needle
  return ['', ...folders]
    .filter(folder => folder !== from && !(entry.type === 'directory' && isAtOrUnder(folder, entry.path)))
    .filter(folder => (folder ? folder.toLowerCase().includes(needle) : !needle))
    .sort((a, b) => typedInFull(b) - typedInFull(a))
    .slice(0, limit)
}

// The folder new files go into after a folder is toggled: opening one makes
// it the place; closing one hands that back to the folder around it when the
// place was it or inside it.
export function folderAfterToggle(current, path, closing) {
  if (!closing) return path
  return isAtOrUnder(current, path) ? parentPath(path) : current
}

// Where `path` ends up when the file or folder `from` moves to `to`.
export function movedPath(path, from, to) {
  return isAtOrUnder(path, from) ? `${to}${path.slice(from.length)}` : path
}

// Type-to-filter over a folder's entries. Case-insensitive substring on the
// entry name, prefixes first, so Enter-opens-the-first-match lands on
// the obvious target ("re" jumps to readme.md before core.md). Order inside
// each tier keeps the listing's own directory-first, alphabetical shape.
export function filterEntries(entries, query) {
  const needle = String(query ?? '').trim().toLowerCase()
  if (!needle) return entries ?? []
  const starts = []
  const contains = []
  for (const entry of entries ?? []) {
    const name = String(entry.name ?? '').toLowerCase()
    if (name.startsWith(needle)) starts.push(entry)
    else if (name.includes(needle)) contains.push(entry)
  }
  return [...starts, ...contains]
}
