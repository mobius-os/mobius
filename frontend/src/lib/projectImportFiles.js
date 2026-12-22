/* Import a project from the owner's computer: read a chosen folder or .zip into clean project-relative files. */

// Folders and files that are machine clutter, not project content.
const SKIPPED_DIRS = new Set(['.git', 'node_modules', '__MACOSX', '.svn', '.hg'])
const SKIPPED_FILES = new Set(['.DS_Store', 'Thumbs.db', 'desktop.ini'])
export const IMPORT_LIMITS = { files: 2000, bytes: 200 * 1024 * 1024 }

function cleanPath(raw) {
  const parts = String(raw || '').replaceAll('\\', '/').split('/').filter(part => part && part !== '.')
  if (parts.some(part => part === '..')) return null
  return parts.join('/')
}

function skipped(path) {
  const parts = path.split('/')
  return parts.some(part => SKIPPED_DIRS.has(part)) || SKIPPED_FILES.has(parts[parts.length - 1])
}

// Given raw entries ({ path, size, read }) return the files to import. A single
// top-level folder wrapping everything (how folders and most zips arrive) is
// removed and offered as the project name.
export function prepareImport(entries, fallbackName = 'Imported project') {
  const cleaned = []
  let ignored = 0
  for (const entry of entries || []) {
    const path = cleanPath(entry.path)
    if (!path || path.endsWith('/')) continue
    if (skipped(path)) { ignored += 1; continue }
    cleaned.push({ ...entry, path })
  }
  const tops = new Set(cleaned.map(entry => entry.path.split('/')[0]))
  const wrapped = cleaned.length > 0 && tops.size === 1 && cleaned.every(entry => entry.path.includes('/'))
  const rootName = wrapped ? [...tops][0] : fallbackName
  const files = wrapped
    ? cleaned.map(entry => ({ ...entry, path: entry.path.slice(rootName.length + 1) }))
    : cleaned
  const bytes = files.reduce((sum, entry) => sum + (Number(entry.size) || 0), 0)
  const problem = files.length === 0
    ? 'There are no files to import.'
    : files.length > IMPORT_LIMITS.files
      ? `That has ${files.length.toLocaleString()} files; the limit is ${IMPORT_LIMITS.files.toLocaleString()}.`
      : bytes > IMPORT_LIMITS.bytes
        ? `That is ${Math.ceil(bytes / 1048576)} MB; the limit is ${IMPORT_LIMITS.bytes / 1048576} MB.`
        : ''
  return { files, rootName, bytes, ignored, problem }
}

// Take the files a file input received, then reset it so the same choice can
// be made again. The input's FileList is live: it must be copied first, or
// resetting the value empties it.
export function takeChosenFiles(input) {
  const files = [...(input?.files || [])]
  if (input) input.value = ''
  return files
}

// Files from <input webkitdirectory> carry their folder path.
export function entriesFromFolder(fileList) {
  return [...(fileList || [])].map(file => ({
    path: file.webkitRelativePath || file.name,
    size: file.size,
    read: async () => new Uint8Array(await file.arrayBuffer()),
  }))
}

async function inflateRaw(bytes) {
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate-raw'))
  return new Uint8Array(await new Response(stream).arrayBuffer())
}

// Read a .zip's central directory. Stored (0) and deflated (8) entries are
// supported, which covers zips made by every common tool.
export function entriesFromZip(buffer) {
  const data = new Uint8Array(buffer)
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength)
  let end = -1
  for (let offset = data.length - 22; offset >= Math.max(0, data.length - 65557); offset -= 1) {
    if (view.getUint32(offset, true) === 0x06054b50) { end = offset; break }
  }
  if (end < 0) throw new Error('That file is not a readable .zip archive.')
  const count = view.getUint16(end + 10, true)
  let cursor = view.getUint32(end + 16, true)
  const decoder = new TextDecoder()
  const entries = []
  for (let index = 0; index < count; index += 1) {
    if (view.getUint32(cursor, true) !== 0x02014b50) throw new Error('That .zip archive is damaged.')
    const flags = view.getUint16(cursor + 8, true)
    const method = view.getUint16(cursor + 10, true)
    const compressedSize = view.getUint32(cursor + 20, true)
    const size = view.getUint32(cursor + 24, true)
    const nameLength = view.getUint16(cursor + 28, true)
    const extraLength = view.getUint16(cursor + 30, true)
    const commentLength = view.getUint16(cursor + 32, true)
    const localOffset = view.getUint32(cursor + 42, true)
    const path = decoder.decode(data.subarray(cursor + 46, cursor + 46 + nameLength))
    cursor += 46 + nameLength + extraLength + commentLength
    if (path.endsWith('/')) continue
    entries.push({
      path,
      size,
      read: async () => {
        if (flags & 0x1) throw new Error(`${path} is encrypted and cannot be imported.`)
        const localNameLength = view.getUint16(localOffset + 26, true)
        const localExtraLength = view.getUint16(localOffset + 28, true)
        const start = localOffset + 30 + localNameLength + localExtraLength
        const raw = data.subarray(start, start + compressedSize)
        if (method === 0) return raw.slice()
        if (method === 8) return inflateRaw(raw)
        throw new Error(`${path} uses an unsupported compression method.`)
      },
    })
  }
  return entries
}

// Write each chosen file into the new project, four at a time, reporting
// progress; returns the files that could not be written, with why. The shell
// loads this only when an import starts.
export async function writeImportedFiles(files, write, onProgress) {
  const failures = []
  let done = 0
  let next = 0
  const worker = async () => {
    while (next < files.length) {
      const file = files[next++]
      try {
        await write(file.path, await file.read())
      } catch (cause) {
        failures.push(`${file.path} (${cause?.message || 'failed'})`)
      }
      done += 1
      onProgress?.(done)
    }
  }
  await Promise.all(Array.from({ length: Math.min(4, files.length) }, worker))
  return failures
}
