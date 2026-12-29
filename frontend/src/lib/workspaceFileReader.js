/* Reads original /data files for the owner through the filesystem API. */
import { apiFetch } from '../api/client.js'
import { fileExtension } from './workspaceFile.js'

export const RASTER_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif', 'image/bmp'])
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

/** A picture's contents: `blob` for pixels, `text` for an SVG, or null when the
 *  file is not a picture. */
export async function readPicture(url, { path, mime }, signal) {
  if (RASTER_TYPES.has(mime)) return { blob: await (await readFileResponse(url, signal)).blob() }
  if (fileExtension(path) !== 'svg') return null
  return { text: await (await readFileResponse(url, signal)).text() }
}

/** The address an <img> shows a picture from; revoke it when done. An SVG is a
 *  document that can hold scripts. A blob: address would run them with the
 *  shell's own access once opened in a tab, so an SVG is a data: address, which
 *  belongs to no site. */
export function pictureUrl({ blob, text }) {
  return blob ? URL.createObjectURL(blob) : `data:image/svg+xml;charset=utf-8,${encodeURIComponent(text)}`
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
  if (RASTER_TYPES.has(mime)) return { kind: 'image', url, ...await readPicture(url, { path, mime }, signal) }
  if (binary) return { kind: 'no-preview', url, message: 'This file type doesn’t have a preview.' }
  const response = await readFileResponse(`${readUrl}&head=1`, signal)
  const text = await response.text()
  // A file can grow past the cap after its metadata was read.
  if (response.headers.has('X-Mobius-Truncated')) return { kind: 'text', text, truncated: true }
  return { kind: fileExtension(path) === 'svg' ? 'image' : 'text', url, text }
}
