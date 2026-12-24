/**
 * The files of queued messages open for editing: the ones already on each
 * message, minus those the owner took off, plus the ones added in this edit.
 *
 * Every file is a chip whose `group` is its message's cid. A chip already on
 * the message carries `saved: true`. Taking one off changes nothing until the
 * edit is saved, so leaving the edit puts it back.
 *
 * A removal counts only against the file list it was made on. Uploading a
 * message written offline can rename its files, and then the same key could
 * mean another file: the removed one shows again instead.
 */
import { useCallback, useMemo, useRef, useState } from 'react'
import { attachmentKeys } from '../chatAttachmentPayload.js'
import { cidOf } from '../messageIdentity.js'
import useFileUpload from '../useFileUpload.js'

const NONE = []

function keysMadeOn(removal, files) {
  const listed = attachmentKeys(files || NONE)
  return removal && removal.listed.length === listed.length
    && removal.listed.every((key, index) => key === listed[index])
    ? removal.keys : NONE
}

function savedChips(message, removal) {
  const cid = cidOf(message)
  const files = message.attachments || NONE
  const keys = attachmentKeys(files)
  const removedKeys = keysMadeOn(removal, files)
  return files.flatMap((file, index) => (removedKeys.includes(keys[index]) ? [] : [{
    id: `saved:${cid}:${keys[index]}`,
    key: keys[index],
    group: cid,
    saved: true,
    status: 'done',
    name: file.name,
    size: file.size,
    // A file still waiting to upload has no server copy to preview, so it is
    // drawn as a named file rather than an empty picture.
    mime_type: file.pending_upload ? undefined : file.mime_type,
  }]))
}

export default function useQueuedEditFiles({ chatId, queuedMessages, deferUnavailable = false }) {
  const { files: added, addFiles, removeFile: removeAdded, forgetFiles, markUploaded } = useFileUpload({
    chatId, deferUnavailable,
  })
  // cid → { keys, listed }: that message's own files the owner took off, not
  // yet saved, and every file it listed at the time.
  // The ref lets a save read them without waiting for a render.
  const [removed, setRemoved] = useState({})
  const removedRef = useRef(removed)
  const commitRemoved = useCallback((next) => {
    removedRef.current = next
    setRemoved(next)
  }, [])
  const forgetRemoved = useCallback((cid) => {
    if (!removedRef.current[cid]) return
    const next = { ...removedRef.current }
    delete next[cid]
    commitRemoved(next)
  }, [commitRemoved])

  const files = useMemo(() => [
    ...(queuedMessages || []).filter(message => message.attachments?.length)
      .flatMap(message => savedChips(message, removed[cidOf(message)])),
    ...added,
  ], [queuedMessages, removed, added])

  const removeFile = useCallback((file) => {
    if (!file.saved) { removeAdded(file.id); return }
    const { attachments } = queuedMessages.find(message => cidOf(message) === file.group)
    commitRemoved({
      ...removedRef.current,
      [file.group]: {
        keys: [...keysMadeOn(removedRef.current[file.group], attachments), file.key],
        listed: attachmentKeys(attachments),
      },
    })
  }, [queuedMessages, removeAdded, commitRemoved])

  /** Keys taken off a message whose files are now `attachments`. */
  const removedKeysFor = useCallback((cid, attachments) => (
    keysMadeOn(removedRef.current[cid], attachments)
  ), [])

  /** Leave one message's edit unsaved: its own files return, added ones go. */
  const discardEdit = useCallback((cid) => {
    forgetRemoved(cid)
    for (const file of added) if (file.group === cid) removeAdded(file.id)
  }, [added, removeAdded, forgetRemoved])

  /** The message now holds `chips`. True when more were added meanwhile. */
  const settleEdit = useCallback((cid, chips) => {
    forgetRemoved(cid)
    const remaining = forgetFiles(new Set(chips.filter(chip => !chip.saved).map(chip => chip.id)))
    return remaining.some(chip => chip.group === cid)
  }, [forgetRemoved, forgetFiles])

  return { files, addFiles, removeFile, removedKeysFor, discardEdit, settleEdit, markUploaded }
}
