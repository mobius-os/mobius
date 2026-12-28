/* A live block opens at the height it had, across reloads and per store. */
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { LIVE_HEIGHT } from '../markdown/liveBlock.js'

function memoryStore(initial = {}) {
  const values = new Map(Object.entries(initial))
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => { values.set(key, String(value)) }, removeItem: key => values.delete(key) }
}

let page = 0
/** The module as a newly loaded page has it. */
const load = () => import(`../markdown/liveHeights.js?page=${page += 1}`)

beforeEach(() => { globalThis.localStorage = memoryStore() })

test('a block opens at the guess once, then at its own height after a reload', async () => {
  const first = await load()
  assert.equal(first.liveHeightFor('<p>A</p>'), LIVE_HEIGHT.start)
  first.rememberLiveHeight('<p>A</p>', 531, 756)
  assert.equal(first.liveHeightFor('<p>A</p>'), 531)
  const reloaded = await load()
  assert.equal(reloaded.liveHeightFor('<p>A</p>'), 531)
  assert.equal(reloaded.liveHeightFor('<p>B</p>'), LIVE_HEIGHT.start)
})

test('a height is known only for the width it was told at, also after a reload', async () => {
  const first = await load()
  first.rememberLiveHeight('block', 531, 756)
  for (const { liveHeightFor, liveHeightKnown } of [first, await load()]) {
    assert.equal(liveHeightKnown('block', 756), true)
    assert.equal(liveHeightKnown('block', 390), false)
    assert.equal(liveHeightFor('block'), 531, 'still the best guess')
  }
  first.rememberLiveHeight('block', 40, 0)
  assert.equal(first.liveHeightFor('block'), 531, 'a frame that is not laid out tells nothing')
})

test('a height kept without its width is still the best guess', async () => {
  const { LIVE_HEIGHTS_KEY, rememberLiveHeight } = await load()
  rememberLiveHeight('block', 531, 756)
  const [[key]] = JSON.parse(globalThis.localStorage.getItem(LIVE_HEIGHTS_KEY))
  globalThis.localStorage = memoryStore({ [LIVE_HEIGHTS_KEY]: JSON.stringify([[key, 420]]) })
  const { liveHeightFor, liveHeightKnown } = await load()
  assert.equal(liveHeightFor('block'), 420)
  assert.equal(liveHeightKnown('block', 756), false)
})

test('only the newest heights are kept, and a block seen again counts as new', async () => {
  const { LIVE_HEIGHTS_LIMIT, liveHeightFor, rememberLiveHeight } = await load()
  for (let index = 0; index < LIVE_HEIGHTS_LIMIT; index += 1) rememberLiveHeight(`block ${index}`, 200, 756)
  rememberLiveHeight('block 0', 300, 756)
  rememberLiveHeight('one more', 400, 756)
  const reloaded = await load()
  assert.equal(reloaded.liveHeightFor('block 0'), 300)
  assert.equal(reloaded.liveHeightFor('one more'), 400)
  assert.equal(liveHeightFor('block 1'), LIVE_HEIGHT.start)
})

test('another store starts from its own heights, and damaged or missing storage from none', async () => {
  const { LIVE_HEIGHTS_KEY, liveHeightFor, rememberLiveHeight } = await load()
  rememberLiveHeight('block', 531, 756)
  globalThis.localStorage = memoryStore()
  assert.equal(liveHeightFor('block'), LIVE_HEIGHT.start)
  for (const damaged of ['{', 'null', '{"a":1}', '[null,["a","tall"]]']) {
    globalThis.localStorage = memoryStore({ [LIVE_HEIGHTS_KEY]: damaged })
    assert.equal(liveHeightFor('block'), LIVE_HEIGHT.start)
  }
  globalThis.localStorage = { getItem: () => { throw new Error('refused') }, setItem: () => { throw new Error('full') } }
  rememberLiveHeight('block', 531, 756)
  assert.equal(liveHeightFor('block'), 531)
})
