/* Text search for a project whose Möbius does not search for us yet (an
   older host): this browser reads its text files one by one. Bounded, so a
   large project cannot turn one query into hundreds of requests or megabytes
   of text; `limited` says when files were left out. */
import { jsonOrThrow } from '../api/client.js'

const TEXT_EXTS = new Set(['html', 'htm', 'css', 'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'json', 'jsonl', 'ndjson', 'ipynb', 'py', 'sh', 'bash', 'yml', 'yaml', 'toml', 'sql', 'rs', 'go', 'java', 'c', 'cpp', 'h', 'xml', 'svg', 'md', 'markdown', 'txt', 'csv', 'tsv', 'tex', 'gitignore'])
export const MAX_SCANNED_FILES = 150
const MAX_FILE_BYTES = 256 * 1024
const MAX_LINES = 300
const MAX_LINES_PER_FILE = 50

const BEFORE_MATCH = 60
const SHOWN = 200

const extensionOf = name => name.slice(name.lastIndexOf('.') + 1).toLowerCase()

// A long line is shown around its first match, as the server's search does.
function aroundMatch(line, needle) {
  const from = Math.max(0, line.toLowerCase().indexOf(needle) - BEFORE_MATCH)
  return `${from ? '…' : ''}${line.slice(from, from + SHOWN)}${line.length > from + SHOWN ? '…' : ''}`
}

/** One page of results in the shape the server's search answers with
 * (backend project_search.py), for the project's file index: its `files`,
 * and whether that listing itself left files out (`truncated`). */
export async function scanProjectText(source, { files, truncated }, query, signal) {
  const needle = query.toLowerCase()
  const starts = file => !file.name.toLowerCase().startsWith(needle)
  const names = files.filter(file => file.path.toLowerCase().includes(needle))
    .sort((a, b) => Number(starts(a)) - Number(starts(b)) || a.path.length - b.path.length)
    .map(({ path, name }) => ({ path, name }))
  const readable = files.filter(file => TEXT_EXTS.has(extensionOf(file.name)))
  const scanned = readable.filter(file => !(file.size > MAX_FILE_BYTES)).slice(0, MAX_SCANNED_FILES)
  const lines = []
  let limited = truncated || readable.length > scanned.length
  for (const { path, name } of scanned) {
    if (lines.length >= MAX_LINES) { limited = true; break }
    let text = ''
    try {
      const response = await source.readFile(path, { signal })
      // Some text formats (a notebook) are served as plain bytes.
      text = (response.headers?.get?.('content-type') || '').includes('application/json')
        ? (await jsonOrThrow(response, 'Read failed:'))?.content
        : response.ok ? await response.text() : ''
    } catch (cause) {
      if (signal?.aborted || cause?.name === 'AbortError') throw cause
      limited = true
    }
    const hits = String(text || '').split('\n')
      .map((value, index) => ({ path, name, line: index + 1, text: value }))
      .filter(hit => hit.text.toLowerCase().includes(needle))
    if (hits.length > MAX_LINES_PER_FILE) limited = true
    lines.push(...hits.slice(0, MAX_LINES_PER_FILE).map(hit => ({ ...hit, text: aroundMatch(hit.text.trim(), needle) })))
  }
  return { names, lines, next: null, limited }
}
