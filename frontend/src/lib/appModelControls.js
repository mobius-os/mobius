// A visible app may ask the shell to open the owner's controls for the models
// that app provides. The message carries nothing but its request id: which app
// comes from AppCanvas, and every change is the owner's own tap in the shell's
// sheet (AppModelControls.jsx).

function reply(source, type, requestId, fields = {}) {
  try {
    source.postMessage({ type: `moebius:${type}`, requestId, ...fields }, '*')
  } catch { /* the frame may have been retired */ }
}

/** The pending request `{requestId, source, sourceVersion}`, or null when it was refused (and answered). */
export function beginAppModelControls({ message, source, sourceVersion, liveVersion, visible, ownerShell, pending, providesModels }) {
  const { requestId } = message
  if (typeof requestId !== 'string' || !requestId || requestId.length > 160) return null
  const refuse = (fields) => { reply(source, 'model-controls-result', requestId, fields); return null }
  if (!visible || sourceVersion !== liveVersion) return refuse({ cancelled: true })
  if (!providesModels) return refuse({ error: 'This app does not provide any models.' })
  if (!ownerShell) return refuse({ error: 'Open this app in Möbius to manage its models.' })
  if (pending) return refuse({ error: 'The model controls are already open.' })
  reply(source, 'model-controls-ack', requestId)
  return { requestId, source, sourceVersion }
}

export function finishAppModelControls({ pendingRef, setPending, result }) {
  const request = pendingRef.current
  if (!request) return
  pendingRef.current = null
  setPending(null)
  reply(request.source, 'model-controls-result', request.requestId, result)
}
