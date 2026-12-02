import { useState, useRef, useEffect, useCallback } from 'react'
import { getDeliveryReadySnapshot } from '../../lib/connectivityStore.js'
import { getAuthHeaders, BASE, chatPath } from '../../api/client.js'

/**
 * Hook encapsulating file upload state and API calls for chat attachments.
 *
 * @param {{ chatId: string, initialFiles?: Array }} options
 * @returns {{
 *   files: Array,
 *   addFiles: (fileList: File[], group?: string) => Promise<void>,
 *   removeFile: (id: string) => void,
 *   discardFiles: () => void,
 *   clearFiles: (opts?: {revoke?: boolean}) => void,
 *   restoreFiles: (files: Array) => void,
 *   releaseFiles: (files: Array) => void,
 * }}
 */
function isUploadInterruption(error) {
  return error instanceof TypeError || error?.name === 'TimeoutError'
    || error?.status === 408 || error?.status === 429 || error?.status >= 500
}

/** A saved draft file as a chip. Only local files keep their original id. */
function restoredFile(file, index) {
  return {
    id: file.id || `restored-${index}-${file.name || 'file'}`,
    name: file.name,
    size: file.size,
    mime_type: file.mime_type,
    objectUrl: file.objectUrl || (file.sourceFile?.type.startsWith('image/')
      ? URL.createObjectURL(file.sourceFile) : null),
    sourceFile: file.sourceFile,
    status: file.status || 'done',
    error: file.error || null,
    group: file.group,
  }
}

export default function useFileUpload({ chatId, initialFiles = [], onFilesChange, deferUnavailable = false }) {
  const [files, setFiles] = useState(() => initialFiles.map(restoredFile))
  // Keep a ref in sync so the unmount cleanup can revoke object URLs
  // without closing over a stale `files` state value.
  const filesRef = useRef(files)
  filesRef.current = files
  // In-flight uploads the caller already gave up on (removed, discarded or
  // unmounted): their late success is discarded instead of shown.
  const discardedIds = useRef(new Set())
  const uploadLimitRef = useRef(null)
  const onFilesChangeRef = useRef(onFilesChange)
  onFilesChangeRef.current = onFilesChange

  // Every action below is wrapped in useCallback and reads its inputs through
  // refs, so the returned identities only change when `chatId` does. Callers
  // put these in dependency arrays (ChatView's `doSend`), and an unstable
  // identity there re-allocates `doSend` on every render, which breaks
  // MsgContent's memo and re-renders the whole transcript on each keystroke.
  const commitFiles = useCallback((nextOrUpdater) => {
    const next = typeof nextOrUpdater === 'function'
      ? nextOrUpdater(filesRef.current)
      : nextOrUpdater
    filesRef.current = next
    setFiles(next)
    onFilesChangeRef.current?.(next)
    return next
  }, [])

  // Revoke any surviving object URLs when the component unmounts —
  // e.g. the user navigated away while files were still staged.
  useEffect(() => () => {
    for (const f of filesRef.current) {
      if (f.objectUrl) URL.revokeObjectURL(f.objectUrl)
      // Completed uploads are durable drafts. In-flight uploads have no saved
      // server name yet, and cannot be restored after this hook unmounts.
      if (f.status === 'uploading') discardedIds.current.add(f.id)
    }
  }, [])

  const discardUpload = useCallback((file) => {
    // The server deletes only drafts no sent message or answer has claimed,
    // so a stale chip or late cleanup can never delete a file in use.
    if (!file?.name) return
    fetch(`${BASE}/api${chatPath(chatId)}/uploads/${encodeURIComponent(file.name)}`, {
      method: 'DELETE', headers: getAuthHeaders(),
    }).catch(() => {})
  }, [chatId])

  // `group` is an opaque caller label kept on each chip, so one upload list
  // can serve several targets (a Question Box keeps each answer's files).
  const addFiles = useCallback(async (fileList, group) => {
    if (!fileList.length) return

    const newChips = fileList.map(f => ({
      id: crypto.randomUUID(),
      group,
      name: f.name,
      size: f.size,
      mime_type: f.type,
      objectUrl: f.type.startsWith('image/') ? URL.createObjectURL(f) : null,
      sourceFile: deferUnavailable ? f : undefined,
      status: deferUnavailable && !getDeliveryReadySnapshot() ? 'deferred' : 'uploading',
      error: null,
    }))
    commitFiles(prev => [...prev, ...newChips])

    if (newChips[0].status === 'deferred') return
    const deferChips = (ids) => commitFiles(prev => prev.map(c => ids.has(c.id)
      ? { ...c, status: 'deferred', error: null } : c))

    // Ask the owning upload route for its effective limit. A server override
    // may lower it, so a client-side literal would mislead the picker.
    if (uploadLimitRef.current?.chatId !== chatId) {
      uploadLimitRef.current = {
        chatId,
        promise: fetch(`${BASE}/api${chatPath(chatId)}/upload-limits`, {
          headers: getAuthHeaders(),
          ...(deferUnavailable ? { signal: AbortSignal.timeout(15_000) } : {}),
        }).then(async res => {
          if (!res.ok) throw Object.assign(
            new Error('Could not check upload limit. Try again.'), { status: res.status },
          )
          const maxBytes = (await res.json()).max_bytes
          if (!Number.isSafeInteger(maxBytes) || maxBytes <= 0) {
            throw new Error('Upload limit is unavailable. Try again.')
          }
          return maxBytes
        }),
      }
    }
    let maxBytes
    try {
      maxBytes = await uploadLimitRef.current.promise
    } catch (error) {
      uploadLimitRef.current = null
      for (const chip of newChips) discardedIds.current.delete(chip.id)
      if (deferUnavailable && isUploadInterruption(error)) {
        deferChips(new Set(newChips.map(chip => chip.id)))
        return
      }
      commitFiles(prev => prev.map(c => newChips.some(chip => chip.id === c.id)
        ? { ...c, status: 'error', error: error.message } : c))
      return
    }

    for (let i = 0; i < newChips.length; i++) {
      const chip = newChips[i]
      // Removal during limit discovery happens before any upload has started.
      if (discardedIds.current.delete(chip.id)) continue
      if (deferUnavailable && !getDeliveryReadySnapshot()) {
        deferChips(new Set([chip.id]))
        continue
      }
      if (fileList[i].size > maxBytes) {
        commitFiles(prev => prev.map(c => c.id === chip.id ? {
          ...c, status: 'error',
          error: `${chip.name} exceeds the ${Math.floor(maxBytes / (1024 * 1024))} MiB upload limit.`,
        } : c))
        continue
      }
      try {
        // Multipart: the browser sets Content-Type with the boundary, so no
        // Content-Type header is sent here (apiFetch also leaves FormData alone).
        const fd = new FormData()
        fd.append('files', fileList[i])
        const res = await fetch(`${BASE}/api${chatPath(chatId)}/uploads`, {
          method: 'POST',
          headers: getAuthHeaders(),
          body: fd,
          ...(deferUnavailable ? { signal: AbortSignal.timeout(120_000) } : {}),
        })
        if (!res.ok) {
          if (deferUnavailable && isUploadInterruption({ status: res.status })) {
            deferChips(new Set([chip.id]))
            continue
          }
          const body = await res.text().catch(() => '')
          let msg = body || 'Upload failed'
          try { msg = JSON.parse(body).detail || msg } catch { /* plain response */ }
          commitFiles(prev => prev.map(c =>
            c.id === chip.id ? { ...c, status: 'error', error: msg } : c
          ))
        } else {
          // Update name from server response (sanitized filename).
          const data = await res.json().catch(() => [])
          const uploaded = data?.[0]
          if (!uploaded?.name) throw new Error('Upload response is missing file metadata')
          if (discardedIds.current.has(chip.id)) {
            discardUpload(uploaded)
            continue
          }
          commitFiles(prev => prev.map(c =>
            c.id === chip.id
              ? { ...c, name: uploaded.name, size: uploaded.size, mime_type: uploaded.mime_type, status: 'done', sourceFile: undefined }
              : c
          ))
        }
      } catch (err) {
        if (deferUnavailable && isUploadInterruption(err)) {
          deferChips(new Set([chip.id]))
          continue
        }
        commitFiles(prev => prev.map(c =>
          c.id === chip.id ? { ...c, status: 'error', error: err.message } : c
        ))
      } finally {
        discardedIds.current.delete(chip.id)
      }
    }
  }, [chatId, commitFiles, discardUpload, deferUnavailable])

  const removeFile = useCallback((id) => {
    // Extract the side effects (URL revoke + network DELETE) from the
    // setFiles updater. React may double-invoke state updaters in
    // Strict Mode, which would fire two DELETE requests for the same
    // file. Compute the next state first, then apply side effects once.
    const removing = filesRef.current.find(c => c.id === id)
    if (removing?.objectUrl) URL.revokeObjectURL(removing.objectUrl)
    commitFiles(prev => prev.filter(c => c.id !== id))
    if (removing?.status === 'uploading') discardedIds.current.add(id)
    if (removing?.status === 'done') discardUpload(removing)
  }, [commitFiles, discardUpload])

  const releaseFiles = useCallback((fileList) => {
    for (const f of fileList || []) {
      if (f.objectUrl) URL.revokeObjectURL(f.objectUrl)
    }
  }, [])

  const clearFiles = useCallback(({ revoke = true } = {}) => {
    const current = filesRef.current
    if (revoke) releaseFiles(current)
    commitFiles([])
  }, [releaseFiles, commitFiles])

  // Drop every held file. The server keeps any a sent message or answer has
  // already claimed, so callers need not work out which ones were sent.
  const discardFiles = useCallback(() => {
    for (const file of filesRef.current) {
      // A failed chip never got a server name; its local name could belong
      // to someone else's draft, so only finished uploads are discarded.
      if (file.status === 'uploading') discardedIds.current.add(file.id)
      else if (file.status === 'done') discardUpload(file)
    }
    clearFiles()
  }, [clearFiles, discardUpload])

  const restoreFiles = useCallback((fileList) => {
    const restored = Array.isArray(fileList) ? fileList.map(restoredFile) : []
    commitFiles(restored)
  }, [commitFiles])

  // A committed send/edit takes ownership of these particular chips without
  // deleting a server upload or affecting files added while saving.
  const forgetFiles = useCallback((ids) => {
    const current = filesRef.current
    releaseFiles(current.filter(file => ids.has(file.id)))
    return commitFiles(current.filter(file => !ids.has(file.id)))
  }, [commitFiles, releaseFiles])

  const markUploaded = useCallback((uploaded) => {
    commitFiles(prev => prev.map(chip => {
      const file = uploaded.get(chip.id)
      return file ? { ...chip, ...file, sourceFile: undefined, status: 'done' } : chip
    }))
  }, [commitFiles])

  return { files, addFiles, removeFile, clearFiles, restoreFiles, releaseFiles, discardFiles, forgetFiles, markUploaded }
}
