/* Reads original /data files for the owner through the filesystem API. */
import { apiFetch } from '../api/client.js'
import { fileExtension } from './workspaceFile.js'

const RASTER_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif', 'image/bmp'])
const TOO_LARGE = 'This file is too large to open here. Ask the agent to work with it instead.'

export async function readFileResponse(url, signal) {
  const response = await apiFetch(url, { signal, timeoutMs: 20000, cache: 'no-store' })
  if (response.ok) return response
  if (response.status === 401 || response.status === 403) throw new Error('You don’t have access to this file.')
  if (response.status === 404) throw new Error('This file no longer exists or has moved.')
  if (response.status === 413) throw new Error(TOO_LARGE)
  throw new Error('Couldn’t open this file.')
}

export async function fileReaderUrl(path, signal) {
  // The reader takes a path relative to its configured root, not /data.
  // Check that boundary before reading so a different root cannot open a
  // same-named file by accident.
  const { root } = await (await readFileResponse('/fs/tree?limit=1', signal)).json()
  const prefix = root === '/' ? '/' : `${root}/`
  if (typeof root !== 'string' || !root.startsWith('/') || !path.startsWith(prefix)) {
    throw new Error('This file is outside the configured file workspace.')
  }
  return `/fs/read?${new URLSearchParams({ path: path.slice(prefix.length) })}`
}

/** An image's bytes, or null when the file is not a picture. An SVG is served
 *  as text, so it is retyped here; shown only through <img>, its scripts and
 *  outside requests never run. */
export async function readImageBlob(url, { path, mime }, signal) {
  if (RASTER_TYPES.has(mime)) return (await readFileResponse(url, signal)).blob()
  if (fileExtension(path) !== 'svg') return null
  return new Blob([await (await readFileResponse(url, signal)).text()], { type: 'image/svg+xml' })
}

export async function readFileMeta(url, signal) {
  return (await readFileResponse(`${url}&meta=1`, signal)).json()
}

/** Everything the file view needs to show one file. `text` is present for any
 *  text file, including an SVG shown as a picture; `url` is absent when the
 *  file is past the size the reader can serve whole. */
export async function openWorkspaceFile(path, signal) {
  const readUrl = await fileReaderUrl(path, signal)
  const { mime_type: mime, is_binary: binary, downloadable } = await readFileMeta(readUrl, signal)
  const url = downloadable ? readUrl : null
  const pdf = mime === 'application/pdf'
  if (!url && (binary || pdf || RASTER_TYPES.has(mime))) return { kind: 'no-preview', message: TOO_LARGE }
  if (pdf) {
    return { kind: 'pdf', url, data: new Uint8Array(await (await readFileResponse(url, signal)).arrayBuffer()) }
  }
  if (RASTER_TYPES.has(mime)) return { kind: 'image', url, blob: await readImageBlob(url, { path, mime }, signal) }
  if (binary) return { kind: 'no-preview', url, message: 'This file type doesn’t have a preview.' }
  const response = await readFileResponse(`${readUrl}&head=1`, signal)
  const text = await response.text()
  // A file can grow past the cap after its metadata was read.
  if (response.headers.has('X-Mobius-Truncated')) return { kind: 'text', text, truncated: true }
  if (fileExtension(path) === 'svg') {
    return { kind: 'image', url, text, blob: new Blob([text], { type: 'image/svg+xml' }) }
  }
  return { kind: 'text', url, text }
}
