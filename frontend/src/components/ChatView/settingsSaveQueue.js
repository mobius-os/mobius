/* Ordered picker saves settle with an explicit outcome. A failed save must not
 * poison the queue, but a handoff must not treat that failure as success. */
export function queueSettingsSave(tailRef, save, chatId, draft) {
  const operation = tailRef.current.then(async () => {
    try {
      const error = await save()
      return { ok: !error, error: error || '', chatId,
        draft: error ? draft : undefined,
        retry: error ? () => queueSettingsSave(tailRef, save, chatId, draft) : undefined }
    } catch {
      return { ok: false, error: 'Network error.', chatId, draft,
        retry: () => queueSettingsSave(tailRef, save, chatId, draft) }
    }
  })
  tailRef.current = operation
  return operation
}

/** The failed picker intent survives its popover. Ignore a superseded save. */
export async function failedSettingsSave(tailRef, chatId) {
  const pending = tailRef.current
  const outcome = await pending
  return tailRef.current === pending && outcome?.ok === false && outcome.chatId === chatId
    ? outcome : null
}

/** Settle a failed save that can no longer be retried, unless a newer one owns the tail. */
export async function discardFailedSettingsSave(tailRef, chatId) {
  const pending = tailRef.current
  const outcome = await pending
  if (tailRef.current === pending && outcome?.ok === false && outcome.chatId === chatId) {
    tailRef.current = Promise.resolve({ ok: true, error: '', chatId })
  }
}

export async function afterSettingsSaved(tailRef, onFailed, handoff, { retryFailed = false, chatId } = {}) {
  let retried = false
  while (true) {
    const pending = tailRef.current
    const outcome = await pending
    if (tailRef.current !== pending) continue // a newer pick owns the tail
    // Only a second, explicit confirmation retries the failed write once.
    if (outcome?.ok === false && outcome.chatId === chatId && retryFailed && !retried) {
      retried = true
      outcome.retry()
      continue
    }
    if (outcome?.ok === false && outcome.chatId === chatId) {
      onFailed(outcome.error)
      return false
    }
    return handoff()
  }
}
