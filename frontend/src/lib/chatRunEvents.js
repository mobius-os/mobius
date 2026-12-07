/** A chat's run starts and finishes, as the shell's system stream reports
 * them, for a surface that follows a chat it does not mount (a helper's chat
 * in the preview panel). Events missed while the stream was down never
 * replay, so a reopened stream notifies every listener once.
 */
const listeners = new Map()

export function notifyChatRun(chatId) {
  for (const listener of listeners.get(String(chatId)) || []) listener()
}

export function notifyChatRunsReopened() {
  for (const callbacks of listeners.values()) for (const listener of callbacks) listener()
}

export function subscribeChatRun(chatId, listener) {
  const id = String(chatId)
  const callbacks = listeners.get(id) || new Set()
  callbacks.add(listener)
  listeners.set(id, callbacks)
  return () => {
    callbacks.delete(listener)
    if (!callbacks.size) listeners.delete(id)
  }
}
