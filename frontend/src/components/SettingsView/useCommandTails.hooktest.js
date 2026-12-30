// Settings › Devices follows each running command's last lines: every read
// starts where the last one ended, nothing is appended twice, a hidden tab
// pauses the reads, and a finished command's lines are dropped.
import test from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../ChatView/hooks/__tests__/react-hook-shim.mjs'
import useCommandTails, { TAIL_POLL_MS } from './useCommandTails.js'

const OUTPUT = [{ seq: 0, text: 'building\n' }, { seq: 1, text: 'done\n' }]
const running = [{ id: 'h1', active_commands: [{ id: 'c1' }] }]

const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise(done => setImmediate(done)) }

function setup(t, { delivered = 1 } = {}) {
  const page = Object.assign(new EventTarget(), { visibilityState: 'visible' })
  const originalDocument = globalThis.document
  const originalFetch = globalThis.fetch
  globalThis.document = page
  const reads = []
  let available = delivered
  globalThis.fetch = async url => {
    const after = Number(new URL(String(url), 'http://local').searchParams.get('after'))
    reads.push(after)
    const chunks = OUTPUT.slice(0, available).filter(chunk => chunk.seq >= after)
    // As the server answers: `next` is one past the last chunk, or `after` when there is none.
    return new Response(JSON.stringify({ chunks, next: chunks.length ? chunks.at(-1).seq + 1 : after, has_more: false }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  }
  t.after(() => { globalThis.document = originalDocument; globalThis.fetch = originalFetch })
  t.mock.timers.enable({ apis: ['setInterval'] })
  return { page, reads, deliver: count => { available = count } }
}

test('each read starts where the last ended, so no line is appended twice', async t => {
  const { reads, deliver } = setup(t)
  const { result, unmount } = renderHook(hosts => useCommandTails(hosts, { follow: true }), running)
  await settle()
  assert.deepEqual(result.current, { c1: 'building\n' })

  t.mock.timers.tick(TAIL_POLL_MS)
  await settle()
  assert.deepEqual(result.current, { c1: 'building\n' })

  deliver(2)
  t.mock.timers.tick(TAIL_POLL_MS)
  await settle()
  assert.deepEqual(result.current, { c1: 'building\ndone\n' })
  assert.deepEqual(reads, [0, 1, 1])
  unmount()
})

test('a hidden tab pauses the reads and showing it again resumes them', async t => {
  const { page, reads } = setup(t)
  page.visibilityState = 'hidden'
  const { result, unmount } = renderHook(hosts => useCommandTails(hosts, { follow: true }), running)
  t.mock.timers.tick(TAIL_POLL_MS * 3)
  await settle()
  assert.deepEqual(reads, [])

  page.visibilityState = 'visible'
  page.dispatchEvent(new Event('visibilitychange'))
  await settle()
  assert.deepEqual(reads, [0])
  assert.deepEqual(result.current, { c1: 'building\n' })
  unmount()
})

test('nothing is read while the page is not following', async t => {
  const { reads } = setup(t)
  const { unmount } = renderHook(hosts => useCommandTails(hosts, { follow: false }), running)
  t.mock.timers.tick(TAIL_POLL_MS * 2)
  await settle()
  assert.deepEqual(reads, [])
  unmount()
})

test("a finished command's lines are dropped and its reads stop", async t => {
  const { reads } = setup(t)
  const { result, rerender, unmount } = renderHook(hosts => useCommandTails(hosts, { follow: true }), running)
  await settle()
  assert.deepEqual(result.current, { c1: 'building\n' })

  rerender([{ id: 'h1', active_commands: [] }])
  await settle()
  assert.deepEqual(result.current, {})
  t.mock.timers.tick(TAIL_POLL_MS * 2)
  await settle()
  assert.deepEqual(reads, [0])
  unmount()
})
