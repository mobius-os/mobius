import { fetchAppModuleBytes } from '../../lib/appModuleBroker.js'
import {
  appFileExportIsCurrent, beginAppFileExport, finishAppFileExport,
  readAppFileExport, saveAppFileExport,
} from '../../lib/appFileExport.js'
import {
  beginAppOwnerGrant, finishAppOwnerGrant, mintAppOwnerGrant, previewAppOwnerGrant,
} from '../../lib/appOwnerGrant.js'
import { beginAppModelControls, finishAppModelControls } from '../../lib/appModelControls.js'
import {
  clearAppFrameStorage,
  isSharedVirtualStorageKey,
  removeAppFrameStorage,
  setAppFrameStorage,
} from '../../lib/appFrameStorage.js'

export function attributedFrameVersion(frames, source) {
  for (const [version, element] of frames) {
    if (element?.contentWindow && element.contentWindow === source) return version
  }
  return null
}

// The same protocol path AppCanvas uses: attribute the sender before a prompt
// occupies the shell, then read only after the person's confirmation.
export function serveAppFileExportRequest({ message, source, frames, liveVersion, visible,
  pendingRef, setPending, appId }) {
  if (message?.type !== 'moebius:file-export') return false
  const sourceVersion = attributedFrameVersion(frames, source)
  if (sourceVersion == null) return true // an unknown/retired frame gets no reply
  const request = beginAppFileExport({ message, source, sourceVersion,
    liveVersion, visible, pending: pendingRef.current, appId })
  if (request) {
    pendingRef.current = request
    setPending(request)
  }
  return true
}

export function retireStaleAppFileExport({ pendingRef, setPending, appId, visible,
  liveVersion, frames }) {
  const request = pendingRef.current
  if (!request || appFileExportIsCurrent({ request, appId, visible, liveVersion,
    sourceVersion: attributedFrameVersion(frames, request.source) })) return false
  return finishAppFileExport({ request, pendingRef, setPending, result: { cancelled: true } })
}

export async function confirmAppFileExport({ pendingRef, setPending, appId,
  getVisible, getLiveVersion, getSourceVersion, getToken,
  readFile = readAppFileExport, saveFile = saveAppFileExport }) {
  const request = pendingRef.current
  if (!request || request.busy) return
  const isCurrent = () => appFileExportIsCurrent({ request, appId,
    visible: getVisible(), liveVersion: getLiveVersion(),
    sourceVersion: getSourceVersion(request.source) })
  if (!isCurrent()) {
    finishAppFileExport({ request, pendingRef, setPending, result: { cancelled: true } })
    return
  }
  const busy = { ...request, busy: true, error: null, controller: new AbortController() }
  pendingRef.current = busy
  setPending(busy)
  try {
    const blob = await readFile({ appId, path: request.path, token: getToken(), signal: busy.controller.signal })
    if (pendingRef.current !== busy) return
    if (!isCurrent()) {
      finishAppFileExport({ request: busy, pendingRef, setPending, result: { cancelled: true } })
      return
    }
    saveFile(blob, request.name)
    finishAppFileExport({ request: busy, pendingRef, setPending, result: { ok: true } })
  } catch (error) {
    if (pendingRef.current !== busy) return
    const failed = { ...request, error: error?.message || 'File export failed.' }
    pendingRef.current = failed
    setPending(failed)
  }
}

// The owner-grant request takes the same gate as the file export: attribute the
// sender, then occupy the one slot only for the live visible frame. The server
// is asked to describe the action at once; the sheet draws what it answers.
export function serveAppOwnerGrantRequest({ message, source, frames, liveVersion, visible,
  pendingRef, setPending, appId }) {
  if (message?.type !== 'moebius:owner-grant') return false
  const sourceVersion = attributedFrameVersion(frames, source)
  if (sourceVersion == null) return true // an unknown/retired frame gets no reply
  const request = beginAppOwnerGrant({ message, source, sourceVersion,
    liveVersion, visible, pending: pendingRef.current, appId })
  if (request) {
    pendingRef.current = request
    setPending(request)
    void previewAppOwnerGrant({ request, pendingRef, setPending })
  }
  return true
}

export function retireStaleAppOwnerGrant({ pendingRef, setPending, appId, visible,
  liveVersion, frames }) {
  const request = pendingRef.current
  if (!request || appFileExportIsCurrent({ request, appId, visible, liveVersion,
    sourceVersion: attributedFrameVersion(frames, request.source) })) return false
  return finishAppOwnerGrant({ request, pendingRef, setPending, result: { cancelled: true } })
}

// Checked at the tap: a request whose frame is no longer the live visible one
// cannot mint, and is cancelled instead.
export function confirmAppOwnerGrant({ pendingRef, setPending, appId, visible,
  liveVersion, frames }) {
  const request = pendingRef.current
  if (request?.phase !== 'ready') return undefined
  if (!appFileExportIsCurrent({ request, appId, visible, liveVersion,
    sourceVersion: attributedFrameVersion(frames, request.source) })) {
    finishAppOwnerGrant({ request, pendingRef, setPending, result: { cancelled: true } })
    return undefined
  }
  return mintAppOwnerGrant({ request, pendingRef, setPending })
}

// The app's own model controls take the same gate: only the live visible frame
// may open the shell's sheet, and it closes with that frame.
export function serveAppModelControlsRequest({ message, source, frames, liveVersion, visible,
  ownerShell, providesModels, pendingRef, setPending }) {
  if (message?.type !== 'moebius:model-controls') return false
  const sourceVersion = attributedFrameVersion(frames, source)
  if (sourceVersion == null) return true // an unknown/retired frame gets no reply
  const request = beginAppModelControls({ message, source, sourceVersion, liveVersion, visible,
    ownerShell, providesModels, pending: pendingRef.current })
  if (request) {
    pendingRef.current = request
    setPending(request)
  }
  return true
}

export function retireStaleAppModelControls({ pendingRef, setPending, visible, liveVersion }) {
  const request = pendingRef.current
  if (request && !(visible && request.sourceVersion === liveVersion)) {
    finishAppModelControls({ pendingRef, setPending, result: { cancelled: true } })
  }
}

export function attributedShellShortcutAction(message, advertisedShortcuts) {
  if (!message || message.type !== 'moebius:shell-shortcut') return null
  const actionId = typeof message.actionId === 'string' ? message.actionId : ''
  if (!actionId) return null
  return (Array.isArray(advertisedShortcuts) ? advertisedShortcuts : [])
    .some(shortcut => shortcut?.actionId === actionId)
    ? actionId
    : null
}

const MEDIA_EVENTS = new Set(['open', 'update', 'close'])
const MEDIA_STATES = new Set(['loading', 'playing', 'paused'])

function appPlaybackRate(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null
  if (value < 0.25 || value > 4) return null
  return Math.round(value * 100) / 100
}

export function appMediaSessionEvent(message) {
  if (!message || message.type !== 'moebius:media-session') return null
  if (!MEDIA_EVENTS.has(message.event)) return null
  const sessionId = typeof message.sessionId === 'string' ? message.sessionId : ''
  if (!sessionId || sessionId.length > 160 || sessionId.trim() !== sessionId) return null
  if (message.event === 'close') return { event: 'close', sessionId }
  const playbackRate = appPlaybackRate(message.playbackRate)
  return {
    event: message.event,
    sessionId,
    title: typeof message.title === 'string'
      ? message.title.trim().slice(0, 120) || 'Playing audio'
      : 'Playing audio',
    playbackState: MEDIA_STATES.has(message.playbackState)
      ? message.playbackState
      : 'loading',
    ...(playbackRate === null ? {} : { playbackRate }),
  }
}

function requestIdOf(message) {
  return typeof message.requestId === 'string' && message.requestId.length <= 160
    ? message.requestId
    : ''
}

export function serveClipboardWrite({ message, source, writeText }) {
  if (!message || message.type !== 'moebius:clipboard-write') return false
  const requestId = requestIdOf(message)
  const text = typeof message.text === 'string' && message.text.length <= 1_000_000
    ? message.text
    : ''
  if (!requestId || !text) return true
  ;(async () => {
    let ok = false
    try { ok = await writeText(text) === true } catch { /* report false */ }
    try {
      source?.postMessage({
        type: 'moebius:clipboard-write-result', requestId, ok,
      }, '*')
    } catch { /* frame detached while copying */ }
  })()
  return true
}

export function serveModuleRequest({
  message,
  source,
  appId,
  frameVersion,
  token,
  moduleUrl,
  fetchModule = fetchAppModuleBytes,
}) {
  const requestId = requestIdOf(message)
  if (!requestId || String(message.appId) !== String(appId)) return false
  const retry = message.retry === 1 ? 1 : 0

  // Acknowledge synchronously: this deadline proves host ownership, not
  // download speed. Awaiting before the ack recreates the cold-cache race.
  try {
    source?.postMessage({ type: 'moebius:module-ack', requestId, appId }, '*')
  } catch { /* detached before ownership acknowledgement */ }

  ;(async () => {
    try {
      const bytes = await fetchModule({
        baseUrl: moduleUrl, token, frameVersion, retry,
      })
      source?.postMessage({
        type: 'moebius:module-result', requestId, appId, ok: true, bytes,
      }, '*', [bytes])
    } catch (error) {
      try {
        source?.postMessage({
          type: 'moebius:module-result', requestId, appId, ok: false,
          error: {
            code: error?.code || 'module-load-failed',
            message: error?.message || 'The app module could not be loaded.',
            status: error?.status ?? null,
          },
        }, '*')
      } catch { /* detached while the request settled */ }
    }
  })()
  return true
}

export function serveStorageRpc({ message, source, host }) {
  const requestId = requestIdOf(message)
  if (!requestId) return false
  const method = typeof message.method === 'string' ? message.method : ''
  const args = Array.isArray(message.args) ? message.args : []
  ;(async () => {
    try {
      const result = await host.handleRpc(source, method, args)
      source?.postMessage({
        type: 'moebius:storage-rpc-result', requestId, ok: true, result,
      }, '*')
    } catch (error) {
      try {
        source?.postMessage({
          type: 'moebius:storage-rpc-result', requestId, ok: false,
          error: {
            name: error?.name || 'Error',
            message: error?.message || String(error),
            code: error?.code,
            status: error?.status,
            path: error?.path,
            writeId: error?.writeId,
            retryable: error?.retryable === true,
            refusedValue: error?.refusedValue,
          },
        }, '*')
      } catch { /* detached while the request settled */ }
    }
  })()
  return true
}

export function applyVirtualStorageMutation(appId, message, emitShared) {
  if (message.type === 'moebius:storage-set') {
    const saved = setAppFrameStorage(appId, message.key, message.value)
    if (saved && isSharedVirtualStorageKey(message.key)) {
      emitShared(message.key, message.value)
    }
    return true
  }
  if (message.type === 'moebius:storage-remove') {
    const removed = removeAppFrameStorage(appId, message.key)
    if (removed && isSharedVirtualStorageKey(message.key)) {
      emitShared(message.key, null)
    }
    return true
  }
  if (message.type === 'moebius:storage-clear') {
    clearAppFrameStorage(appId)
    return true
  }
  return false
}

/** The outcome of a frame's nav-push. Only a visible canvas with a history
 *  owner installs a sentinel; any other host rejects, never acknowledges. */
export function navPushOutcome({ visible, onNavPush, appId, message }) {
  if (!visible || typeof onNavPush !== 'function') return false
  return onNavPush(appId, {
    requestId: message.requestId,
    label: message.label,
    reversible: message.reversible === true,
    userActivated: message.userActivated,
  })
}
