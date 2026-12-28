/* What the file view is given: one read of the file, or a reason it cannot be shown. */
import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'
import { openWorkspaceFile, pictureUrl } from '../workspaceFileReader.js'

const originalFetch = globalThis.fetch
afterEach(() => { globalThis.fetch = originalFetch })

/** Serves one file the way the filesystem routes do; returns the reads made of its contents. */
function serve(meta, { body = 'text', truncated = false } = {}) {
  const reads = []
  globalThis.fetch = async requested => {
    const url = new URL(requested, 'https://mobius.example')
    if (url.pathname.endsWith('/fs/tree')) return Response.json({ root: '/data' })
    if (url.searchParams.has('meta')) return Response.json(meta)
    reads.push(url.searchParams.toString())
    return new Response(body, { headers: truncated ? { 'X-Mobius-Truncated': '1' } : {} })
  }
  return reads
}

test('a file past the reader’s cap is explained without being read, and offers no download', async () => {
  for (const mime of ['application/zip', 'application/pdf', 'image/png']) {
    const reads = serve({ mime_type: mime, is_binary: true, downloadable: false })
    const file = await openWorkspaceFile('/data/big')
    assert.equal(file.kind, 'no-preview', mime)
    assert.match(file.message, /too large/, mime)
    assert.ok(!file.url, mime)
    assert.deepEqual(reads, [], mime)
  }
})

test('the beginning of a long text file shows, and offers no download even if it grew just now', async () => {
  for (const downloadable of [false, true]) {
    serve({ mime_type: 'text/plain', is_binary: false, downloadable }, { body: 'first line', truncated: true })
    const file = await openWorkspaceFile('/data/big.log')
    assert.equal(file.text, 'first line')
    assert.equal(file.truncated, true)
    assert.ok(!file.url)
  }
})

test('an SVG is a picture that keeps its source; an unknown binary can still be downloaded', async () => {
  serve({ mime_type: 'image/svg+xml', is_binary: false, downloadable: true }, { body: '<svg/>' })
  const svg = await openWorkspaceFile('/data/logo.svg')
  assert.equal(svg.kind, 'image')
  assert.equal(svg.text, '<svg/>')

  const reads = serve({ mime_type: 'application/zip', is_binary: true, downloadable: true })
  const archive = await openWorkspaceFile('/data/a.zip')
  assert.equal(archive.kind, 'no-preview')
  assert.equal(archive.url, '/fs/read?path=a.zip')
  assert.deepEqual(reads, [])
})

test('an SVG is never given an address that belongs to the shell, where its scripts could run', async () => {
  const source = '<svg xmlns="http://www.w3.org/2000/svg"><script>alert("#1 %")</script></svg>'
  serve({ mime_type: 'image/svg+xml', is_binary: false, downloadable: true }, { body: source })
  const svg = await openWorkspaceFile('/data/logo.svg')
  assert.equal(svg.blob, undefined)
  const address = pictureUrl(svg)
  assert.match(address, /^data:image\/svg\+xml[;,]/)
  assert.equal(await (await originalFetch(address)).text(), source)

  serve({ mime_type: 'image/png', is_binary: true, downloadable: true })
  const png = pictureUrl(await openWorkspaceFile('/data/logo.png'))
  assert.match(png, /^blob:/)
  URL.revokeObjectURL(png)
})
