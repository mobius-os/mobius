/* A legacy Restart card: a transcript card earlier releases saved to ask for a
   restart. Restarts are owner requests now; migration 0134 closed every open
   card, so these only read back how each one ended and are never answerable. */
export function isRestartCardAction(action) {
  return action?.type === 'restart' && [1, 2].includes(action?.version)
}


export function restartCardStatusLabel(action) {
  if (!isRestartCardAction(action)) return ''
  if (action.observation?.observed_at) return 'Möbius restarted'
  return ({
    restart_requested: 'Restart requested',
    activated: 'Möbius restarted',
    deferred: 'Waiting for a later restart',
    responded: 'Response sent',
    expired: 'Restart request closed',
    uncertain: 'Restart outcome needs review',
    activation_uncertain: 'Restart outcome needs review',
    failed: 'Restart not completed',
  })[action.status] || ''
}


export function restartCardStatusDetail(action) {
  if (!isRestartCardAction(action)) return ''
  if (action.observation?.observed_at) {
    return ({
      pending: 'The chat is waiting to continue. The agent still needs to check which changes loaded.',
      delivered: 'The chat resumed to check which changes loaded.',
      cancelled: 'This card is no longer waiting to resume the chat. Detecting a restart does not confirm which changes loaded.',
    })[action.observation.continuation] || 'The agent still needs to check which changes loaded.'
  }
  return ({
    restart_requested: 'Möbius is draining active work and will restart once.',
    activated: 'A later ready server was observed. The agent will check whether these changes loaded.',
    deferred: 'This work remains linked and the agent will resume after a later restart.',
    responded: 'This card did not restart Möbius. The agent will respond to what you wrote instead.',
    expired: 'Nothing was restarted from this card. The agent can check whether a restart is still needed and ask again.',
    uncertain: 'Nothing will be replayed automatically. The agent will check the current state before asking again.',
    activation_uncertain: 'Nothing will be replayed automatically. The agent will check the current state before asking again.',
    failed: 'Nothing will be replayed automatically. The agent will check the current state before asking again.',
  })[action.status] || ''
}
