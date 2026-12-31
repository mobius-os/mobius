// In which chats shared with the owner her messages go to her own agent, until
// this page is closed. Every other one asks the chat's own agent.
const picked = new Set()
const listeners = new Set()

export const ownAgentPicks = {
  has: inviteId => picked.has(inviteId),
  set(inviteId, own) {
    if (own) picked.add(inviteId)
    else picked.delete(inviteId)
    for (const listener of listeners) listener()
  },
  subscribe(listener) {
    listeners.add(listener)
    return () => listeners.delete(listener)
  },
}
