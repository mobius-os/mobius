/* The owner-requests block's local state, one record per chat.

   The workspace keeps a copy of a chat mounted in each world (Standard and
   Builder), so the block is mounted twice. Its picks, typed replies, files
   and sends in flight are the chat's, not a copy's: both copies render this
   one record, as question cards share theirs (QuestionCard's answerDraft) and
   upload chips theirs (useFileUpload's `shareKey`). Every change to the
   drafts or files is saved here, from whichever copy or response made it, so
   the saved drafts are always the record's. The record is dropped once no
   copy is mounted and nothing is on its way, so the next mount starts from
   the saved drafts. */

import { useCallback, useLayoutEffect, useSyncExternalStore } from 'react'
import { readOwnerRequestDrafts, writeOwnerRequestDrafts } from './questionDraft.js'
import { initialOwnerRequestsLocal, ownerRequestsReducer } from './ownerRequests.js'

const records = new Map()

// Saved files are given ids unique to the record that read them.
let reads = 0

function recordFor(chatId) {
  let record = records.get(chatId)
  if (!record) {
    const saved = readOwnerRequestDrafts(chatId)
    reads += 1
    const files = saved.files.map((file, index) => ({ ...file, id: `restored-${reads}-${index}-${file.name}` }))
    record = { chatId, state: initialOwnerRequestsLocal(saved.drafts, files), listeners: new Set(), mounts: 0 }
    records.set(chatId, record)
  }
  return record
}

function release(record) {
  // Kept while a send or an upload is on its way (the shared upload chips are
  // kept as long), so its outcome lands here and a copy mounted meanwhile
  // finds the same record.
  const busy = record.state.submitting || Object.keys(record.state.held).length > 0
    || record.state.files.some(file => file.status === 'uploading')
  if (record.mounts <= 0 && !busy && records.get(record.chatId) === record) records.delete(record.chatId)
}

export function dispatchOwnerRequests(record, action) {
  const before = record.state
  record.state = ownerRequestsReducer(before, action)
  if (record.state === before) return
  if (record.state.drafts !== before.drafts || record.state.files !== before.files) {
    writeOwnerRequestDrafts(record.chatId, { drafts: record.state.drafts, files: record.state.files })
  }
  for (const notify of record.listeners) notify()
  release(record)
}

/** The chat's record as `[state, dispatch, files]`, where `files` seeds the
 * shared upload chips when they are first created. */
export function useOwnerRequestsLocal(chatId) {
  const record = recordFor(chatId)
  const subscribe = useCallback(notify => {
    const live = recordFor(chatId)
    live.listeners.add(notify)
    return () => live.listeners.delete(notify)
  }, [chatId])
  const state = useSyncExternalStore(subscribe, () => recordFor(chatId).state, () => recordFor(chatId).state)
  const dispatch = useCallback(action => dispatchOwnerRequests(recordFor(chatId), action), [chatId])
  // A layout effect, ahead of the panel's own, so a change they make while
  // mounting never finds the record unheld and drops it.
  useLayoutEffect(() => {
    const live = recordFor(chatId)
    live.mounts += 1
    return () => { live.mounts -= 1; release(live) }
  }, [chatId])
  return [state, dispatch, record.state.files]
}

/** Test seams: the live record of a chat (created from its saved drafts),
 * and forgetting every record, as a fresh page would. */
export const ownerRequestsRecord = recordFor
export function forgetOwnerRequestsRecords() { records.clear() }
