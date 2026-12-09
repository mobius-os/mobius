import { cidOf } from './messageIdentity.js'

// The first pending owner message belongs in the conversation, not in the
// queue tray. The queue remains its single owner until the same cid appears
// in the transcript; subsequent messages still use the ordinary queue.
export function firstInlinePendingMessage(messages, pendingMessages) {
  if (messages.some(message => !message.hidden && (
    message.role === 'user' || message.role === 'assistant'
  ))) return null
  const first = pendingMessages[0]
  if (!first || first.hidden || first.held || first.recoveryAvailable
      || !cidOf(first)) return null
  return first
}
