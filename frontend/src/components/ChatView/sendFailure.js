export function isPendingQuestionSendFailure(error) {
  return Number(error?.status) === 409
    && error?.code === 'pending_question_open'
}

export function isModelSelectionRequiredFailure(error) {
  return Number(error?.status) === 409
    && error?.code === 'model_selection_required'
}

// A helper's chat belongs to the parent agent that started it. The server
// refuses a send there that the helper cannot take directly: one not from the
// owner, to an app's helper, or to a helper that was stopped, waits on its
// parent, or has nowhere to return a result. Retrying the same send now
// cannot succeed, so the notice never offers it.
export function isHelperChatSendFailure(error) {
  return Number(error?.status) === 409
    && error?.code === 'delegation_managed'
}

// The notice links these words to the parent chat when the server names it.
export const HELPER_CHAT_SEND_LINK_TEXT = 'parent chat'
export const HELPER_CHAT_SEND_MESSAGE = `This is a helper’s chat. Message it from its ${HELPER_CHAT_SEND_LINK_TEXT}.`

// An owner send the helper can't take now carries a `reason` and says why;
// any other refusal keeps the fixed notice.
export function helperChatSendMessage(error) {
  if (!error?.reason || !error?.detail) return HELPER_CHAT_SEND_MESSAGE
  return error.detail.includes(HELPER_CHAT_SEND_LINK_TEXT)
    ? error.detail
    : `${error.detail} Open its ${HELPER_CHAT_SEND_LINK_TEXT}.`
}

export function isAmbiguousSendFailure(error) {
  return error?.name === 'ChatTransportError'
    || error?.name === 'AbortError'
}

export function shouldConfirmAmbiguousSend(error) {
  return isAmbiguousSendFailure(error) && !error?.outboxRetained
}

// A send that made it into the durable outbox must remain owned by that
// outbox, not be put back in the composer: the shell drain replays the exact
// cid after the restart/reconnect. The outbox write happens before transport
// begins, so `outboxRetained` is the only honest signal. A restart or offline
// state without a retained write (IndexedDB unavailable or quota-blocked) has
// nothing that will replay, so the draft must go back to the composer.
export function shouldKeepQueuedAfterSendFailure(error) {
  return error?.outboxRetained === true
}

// The send attempt's own reachability verdict outranks a later snapshot.
function sendWasOnline(error, online) {
  if (error?.sendReachability === 'offline') return false
  if (error?.sendReachability === 'online') return true
  return online
}

export function sendFailureMessage(error, { online = true } = {}) {
  const retained = error?.outboxRetained === true
  if (!sendWasOnline(error, online)) {
    return retained
      ? 'You’re offline. Your message is queued and will send when you reconnect.'
      : 'You’re offline. Your message is back in the composer—send it when you reconnect.'
  }
  if (isAmbiguousSendFailure(error)) {
    if (retained) {
      return error?.name === 'AbortError'
        ? 'Möbius took too long to confirm the send. Your message is queued and will retry automatically.'
        : 'Möbius couldn’t confirm the send. Your message is queued and will retry automatically.'
    }
    return 'Checking whether that message reached the chat… It’s safe here while Möbius confirms.'
  }
  const status = Number(error?.status)
  if (status === 503 || status >= 500) {
    if (retained) {
      return 'Möbius can’t save messages right now. Your message is queued and will retry automatically.'
    }
    return 'Möbius can’t save messages right now. Your message is back in the composer—try again in a moment.'
  }
  if (status === 429) {
    if (retained) {
      return 'Möbius is receiving too many requests right now. Your message is queued and will retry automatically.'
    }
    return 'Möbius is receiving too many requests right now. Your message is back in the composer—wait a moment and try again.'
  }
  if (status === 401 || status === 403) {
    if (retained) {
      return 'Möbius needs you to sign in again. Your message is queued for this owner and will resume afterward.'
    }
    return 'Möbius needs you to sign in again before sending. Your message is safe in the composer.'
  }
  if (isPendingQuestionSendFailure(error)) {
    return 'Answer the pending question above, or Stop the turn. Your message is safe in the composer.'
  }
  if (isModelSelectionRequiredFailure(error)) {
    return 'Choose a model before sending. Your message is safe in the composer.'
  }
  if (isHelperChatSendFailure(error)) return helperChatSendMessage(error)
  if (retained) {
    return 'Möbius couldn’t confirm the send. Your message is queued and will retry automatically.'
  }
  return 'Möbius couldn’t send the message. It’s back in the composer—try again.'
}

// A send that never took the composer draft put nothing
// back in the composer, so its failure must not point there. Tapping it again
// reuses the unconfirmed send's identity, so a retry cannot send it twice.
export function detachedSendFailureMessage(error, { online = true } = {}) {
  if (error?.outboxRetained === true) return sendFailureMessage(error, { online })
  if (!sendWasOnline(error, online)) return 'You’re offline. Try again when you reconnect.'
  if (isHelperChatSendFailure(error)) return helperChatSendMessage(error)
  if (isAmbiguousSendFailure(error)) {
    return 'Möbius couldn’t confirm the send. It’s safe to try again.'
  }
  return 'Möbius couldn’t send the message. Try again in a moment.'
}

// An empty Send asks the server to run the queue a Stop held. Nothing left the
// composer and the queue stays queued, so say that instead of a draft message.
export function queueSendFailureMessage(error) {
  if (isPendingQuestionSendFailure(error)) {
    return 'Answer the pending question above first. Your queued messages are unchanged.'
  }
  if (isModelSelectionRequiredFailure(error)) {
    return 'Choose a model before sending. Your queued messages are unchanged.'
  }
  if (isHelperChatSendFailure(error)) {
    return `${helperChatSendMessage(error)} Your queued messages are unchanged.`
  }
  // A refusal says why; retrying would not change it.
  const status = Number(error?.status)
  if (status >= 400 && status < 500 && error?.detail) {
    return `${error.detail} Your queued messages are unchanged.`
  }
  return 'Möbius couldn’t send the queued messages. They’re still queued—try again.'
}
