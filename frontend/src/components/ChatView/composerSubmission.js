/**
 * A composer draft is sendable when it contains visible text or at least one
 * completed or locally staged attachment. Live upload chips carry a status; attachment metadata
 * restored from storage or copied from a queued message is already complete
 * and therefore has no status.
 */
export function hasSendablePayload(text, attachments = []) {
  if (String(text || '').trim()) return true
  return (attachments || []).some(attachment => (
    attachment
    && typeof attachment.name === 'string'
    && attachment.name.length > 0
    && (attachment.status === undefined || attachment.status === 'done' || attachment.status === 'deferred')
  ))
}

/**
 * Whether the queue waits for the owner's send: a Stop held it (the server
 * marks each held row `held`) and no turn is running. The composer is then
 * idle rather than offering a Stop with nothing left to stop, and the owner
 * (never a shared-browser guest, whom the server refuses) is offered an empty
 * Send that runs the whole queue.
 */
export function queueAwaitsOwnerSend({ turnActive, pendingMessages }) {
  return !turnActive && (pendingMessages || []).some(row => row?.held === true)
}

/** Whether a turn runs or the queue is about to start one: not a queue a Stop
 * held, nor a rejected message kept only for the owner to recover, nor any
 * queue behind a pause that waits (`queuePaused`: a provider limit, storage,
 * memory, a busy model, a restart that needs Resume), which can last hours
 * with nothing running. */
export function turnRunsOrWaits({ turnActive, pendingMessages, queuePaused = false }) {
  return turnActive || (!queuePaused && !queueAwaitsOwnerSend({ turnActive, pendingMessages })
    && (pendingMessages || []).some(row => !row.recoveryAvailable))
}
