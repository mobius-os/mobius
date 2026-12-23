import test from 'node:test'
import assert from 'node:assert/strict'

import { renderHook } from './react-hook-shim.mjs'
import { deferredFileMetadata } from '../../chatAttachmentPayload.js'
import useQueuedEditFiles from '../useQueuedEditFiles.js'

const picture = name => ({ name, size: 5, mime_type: 'image/png' })
const MESSAGES = [
  { cid: 'q1', content: 'Look', attachments: [picture('a.png'), picture('b.png')] },
  { cid: 'q2', content: 'No files' },
]

function mountFiles(queuedMessages = MESSAGES) {
  const props = { chatId: 'chat-1', queuedMessages }
  const hook = renderHook(() => useQueuedEditFiles(props))
  return {
    props,
    rerender: () => hook.rerender(),
    get current() { return hook.result.current },
    names: () => hook.result.current.files.map(file => file.name),
  }
}

test('a queued message brings its own files, and leaving the edit puts a removed one back', () => {
  const edit = mountFiles()
  assert.deepEqual(edit.names(), ['a.png', 'b.png'])
  assert.ok(edit.current.files.every(file => file.saved && file.group === 'q1' && file.status === 'done'))

  edit.current.removeFile(edit.current.files[0])
  assert.deepEqual(edit.names(), ['b.png'])
  assert.deepEqual(edit.current.removedKeysFor('q1', MESSAGES[0].attachments), ['0:a.png'])
  edit.current.discardEdit('q1')
  assert.deepEqual(edit.names(), ['a.png', 'b.png'])
  assert.deepEqual(edit.current.removedKeysFor('q1', MESSAGES[0].attachments), [])
})

test('a saved edit forgets its removals once the message has changed', () => {
  const edit = mountFiles()
  edit.current.removeFile(edit.current.files[0])
  edit.props.queuedMessages = [{ ...MESSAGES[0], attachments: [picture('b.png')] }]
  edit.rerender()
  assert.equal(edit.current.settleEdit('q1', edit.current.files), false, 'nothing more was added')
  assert.deepEqual(edit.names(), ['b.png'])
  edit.props.queuedMessages = MESSAGES
  edit.rerender()
  assert.deepEqual(edit.names(), ['a.png', 'b.png'], 'the settled removal does not come back')
})

test('one of two same-named files can be taken off, and one still to upload has no picture', () => {
  const blob = new Blob(['x'], { type: 'image/png' })
  const offline = deferredFileMetadata([{ name: 'image.png', blob }, { name: 'image.png', blob }])
  const edit = mountFiles([{ cid: 'q1', content: '', attachments: offline }])
  assert.equal(new Set(edit.current.files.map(file => file.id)).size, 2)
  assert.ok(edit.current.files.every(file => file.mime_type === undefined))
  edit.current.removeFile(edit.current.files[1])
  assert.deepEqual(edit.current.removedKeysFor('q1', offline), ['1:image.png'])
  assert.deepEqual(edit.names(), ['image.png'])

  // Its upload renames the second one: the removal must not land on the first.
  const uploaded = [picture('image.png'), picture('image_1.png')]
  assert.deepEqual(edit.current.removedKeysFor('q1', uploaded), [])
  edit.props.queuedMessages = [{ cid: 'q1', content: '', attachments: uploaded }]
  edit.rerender()
  assert.deepEqual(edit.names(), ['image.png', 'image_1.png'])
  edit.current.removeFile(edit.current.files[1])
  assert.deepEqual(edit.current.removedKeysFor('q1', uploaded), ['0:image_1.png'])
})
