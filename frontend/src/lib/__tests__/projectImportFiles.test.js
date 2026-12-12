import test from 'node:test'
import assert from 'node:assert/strict'
import { entriesFromZip, prepareImport } from '../projectImportFiles.js'

const encoder = new TextEncoder()

async function deflateRaw(bytes) {
  const stream = new Blob([bytes]).stream().pipeThrough(new CompressionStream('deflate-raw'))
  return new Uint8Array(await new Response(stream).arrayBuffer())
}

// A minimal zip writer (no CRC checking on read) so the reader is exercised
// with both stored and deflated entries, as real tools produce them.
async function makeZip(files) {
  const locals = []
  const centrals = []
  let offset = 0
  for (const [path, text, compress] of files) {
    const name = encoder.encode(path)
    const raw = encoder.encode(text)
    const body = compress ? await deflateRaw(raw) : raw
    const local = new Uint8Array(30 + name.length + body.length)
    const lv = new DataView(local.buffer)
    lv.setUint32(0, 0x04034b50, true); lv.setUint16(8, compress ? 8 : 0, true)
    lv.setUint32(18, body.length, true); lv.setUint32(22, raw.length, true); lv.setUint16(26, name.length, true)
    local.set(name, 30); local.set(body, 30 + name.length)
    const central = new Uint8Array(46 + name.length)
    const cv = new DataView(central.buffer)
    cv.setUint32(0, 0x02014b50, true); cv.setUint16(10, compress ? 8 : 0, true)
    cv.setUint32(20, body.length, true); cv.setUint32(24, raw.length, true); cv.setUint16(28, name.length, true)
    cv.setUint32(42, offset, true); central.set(name, 46)
    locals.push(local); centrals.push(central); offset += local.length
  }
  const centralSize = centrals.reduce((sum, part) => sum + part.length, 0)
  const end = new Uint8Array(22)
  const ev = new DataView(end.buffer)
  ev.setUint32(0, 0x06054b50, true); ev.setUint16(8, files.length, true); ev.setUint16(10, files.length, true)
  ev.setUint32(12, centralSize, true); ev.setUint32(16, offset, true)
  return new Blob([...locals, ...centrals, end]).arrayBuffer()
}

test('a zip with stored and deflated files reads back exactly', async () => {
  const zip = await makeZip([
    ['site/index.html', '<h1>Hello</h1>', false],
    ['site/css/style.css', 'body { color: red; }'.repeat(20), true],
  ])
  const entries = entriesFromZip(zip)
  assert.deepEqual(entries.map(entry => entry.path), ['site/index.html', 'site/css/style.css'])
  const text = new TextDecoder().decode(await entries[1].read())
  assert.equal(text, 'body { color: red; }'.repeat(20))
})

test('a non-zip file is rejected with a plain explanation', () => {
  assert.throws(() => entriesFromZip(encoder.encode('not a zip').buffer), /not a readable \.zip/)
})

test('a single wrapping folder becomes the project name and clutter is skipped', () => {
  const entry = (path, size = 10) => ({ path, size, read: async () => new Uint8Array() })
  const prepared = prepareImport([
    entry('Orbs/index.html'), entry('Orbs/js/game.js'), entry('Orbs/.git/config'),
    entry('Orbs/node_modules/x/index.js'), entry('Orbs/.DS_Store'), entry('__MACOSX/Orbs/._index.html'),
  ])
  assert.equal(prepared.rootName, 'Orbs')
  assert.deepEqual(prepared.files.map(file => file.path), ['index.html', 'js/game.js'])
  assert.equal(prepared.ignored, 4)
  assert.equal(prepared.problem, '')
})

test('loose files keep their paths, and unsafe or empty imports are refused', () => {
  const entry = (path, size = 10) => ({ path, size, read: async () => new Uint8Array() })
  const loose = prepareImport([entry('a.txt'), entry('docs/b.md')], 'My upload')
  assert.equal(loose.rootName, 'My upload')
  assert.deepEqual(loose.files.map(file => file.path), ['a.txt', 'docs/b.md'])
  assert.deepEqual(prepareImport([entry('../escape.txt')]).files, [])
  assert.match(prepareImport([]).problem, /no files/)
  assert.match(prepareImport([entry('big.bin', 300 * 1024 * 1024)]).problem, /limit is 200 MB/)
})

test('chosen files survive resetting the picker, even though its file list is live', async () => {
  const { takeChosenFiles } = await import('../projectImportFiles.js')
  const live = [{ name: 'a.txt' }, { name: 'b.txt' }]
  const input = {
    get files() { return live },
    set value(next) { if (next === '') live.length = 0 },
  }
  const taken = takeChosenFiles(input)
  assert.deepEqual(taken.map(file => file.name), ['a.txt', 'b.txt'])
  assert.equal(live.length, 0, 'the picker itself is reset')
})
