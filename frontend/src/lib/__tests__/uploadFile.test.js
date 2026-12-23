/* Chat uploads send bytes read in the page: Safari sends an empty request for a File on disk. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import { deliverIntent } from '../../components/ChatView/chatOutbox.js'
import { requestOutboxDelivery, uploadStagedFiles } from '../../components/ChatView/chatOutboxTransport.js'
import useFileUpload from '../../components/ChatView/useFileUpload.js'
import { inMemoryCopy } from '../uploadFile.js'

const MiB = 1024 * 1024
const picture = () => new File(['picture bytes'], 'shot (1).png', { type: 'image/png' })

// A Blob appended with a name becomes a File inside FormData, so what the
// caller passed is only visible at append itself.
function recordUploads(t, reply) {
  const parts = []
  const append = FormData.prototype.append
  t.mock.method(FormData.prototype, 'append', function (field, value, name) {
    parts.push({ field, value, name })
    return append.call(this, field, value, name)
  })
  t.mock.method(globalThis, 'fetch', async url => (
    String(url).endsWith('/upload-limits')
      ? Response.json({ max_bytes: 50 * MiB, max_request_bytes: 64 * MiB })
      : Response.json(reply)
  ))
  return parts
}

async function assertSentFromMemory(parts) {
  assert.equal(parts.length, 1)
  const [part] = parts
  assert.equal(part.field, 'files')
  assert.equal(part.value instanceof File, false, 'the File on disk is never sent')
  assert.equal(part.value.type, 'image/png')
  assert.equal(await part.value.text(), 'picture bytes')
  assert.equal(part.name, 'shot (1).png')
}

test('a file that can no longer be read fails instead of uploading nothing', async () => {
  const gone = picture()
  gone.arrayBuffer = async () => { throw new DOMException('The file could not be read.', 'NotReadableError') }
  await assert.rejects(inMemoryCopy(gone), { name: 'NotReadableError' })
})

test('a file held with a queued message is uploaded from memory', async t => {
  const parts = recordUploads(t, [{ name: 'shot__1_.png', size: 13, mime_type: 'image/png' }])
  const { attachments } = await uploadStagedFiles('chat', [{ name: 'shot (1).png', blob: picture() }])
  assert.equal(attachments[0].name, 'shot__1_.png')
  await assertSentFromMemory(parts)
})

test('a queued file that can no longer be read is refused rather than retried forever', async t => {
  const parts = recordUploads(t, [])
  const gone = picture()
  gone.arrayBuffer = async () => { throw new DOMException('The file could not be read.', 'NotReadableError') }
  const outcome = await deliverIntent(
    { chatId: 'chat', cid: 'c1', body: { content: 'look' }, files: [{ name: gone.name, blob: gone }] },
    requestOutboxDelivery,
  )
  assert.equal(outcome, 'failed')
  assert.equal(parts.length, 0)
})

// Reports `size` without holding it, and counts how often its bytes are read.
function bigVideo(size) {
  const blob = new File(['x'], 'clip.mp4', { type: 'video/mp4' })
  const video = { name: blob.name, blob, reads: 0 }
  Object.defineProperty(blob, 'size', { value: size })
  blob.arrayBuffer = async () => { video.reads += 1; return new ArrayBuffer(1) }
  return video
}

for (const [what, sizes] of [
  ['a queued file over the per-file limit', [51 * MiB]],
  ['queued files that together exceed the request limit', [40 * MiB, 40 * MiB]],
]) {
  test(`${what} is refused without being read`, async t => {
    const parts = recordUploads(t, [])
    const files = sizes.map(bigVideo)
    const outcome = await deliverIntent(
      { chatId: 'chat', cid: 'c1', body: { content: 'look' }, files }, requestOutboxDelivery,
    )
    assert.equal(outcome, 'failed')
    assert.deepEqual(files.map(file => file.reads), sizes.map(() => 0))
    assert.equal(parts.length, 0)
  })
}

test('a queued file waits, unread, while the limits cannot be checked', async t => {
  t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 503 }))
  const video = bigVideo(10 * MiB)
  const outcome = await deliverIntent(
    { chatId: 'chat', cid: 'c1', body: { content: 'look' }, files: [video] }, requestOutboxDelivery,
  )
  assert.equal(outcome, 'retry')
  assert.equal(video.reads, 0)
})

test('a file attached in the composer is uploaded from memory', async t => {
  const parts = recordUploads(t, [{ name: 'shot__1_.png', size: 13, mime_type: 'image/png' }])
  const hook = renderHook(() => useFileUpload({ chatId: 'chat' }))
  await hook.result.current.addFiles([picture()])
  assert.equal(hook.result.current.files[0].status, 'done')
  await assertSentFromMemory(parts)
  hook.unmount()
})

test('removing a file while it is being read never starts its upload', async t => {
  const parts = recordUploads(t, [])
  const hook = renderHook(() => useFileUpload({ chatId: 'chat' }))
  const slow = picture()
  slow.arrayBuffer = async () => {
    hook.result.current.removeFile(hook.result.current.files[0].id)
    return new ArrayBuffer(0)
  }
  await hook.result.current.addFiles([slow])
  assert.deepEqual(hook.result.current.files, [])
  assert.equal(parts.length, 0)
  hook.unmount()
})
