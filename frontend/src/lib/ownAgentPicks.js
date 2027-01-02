// Whom the owner's next message in a shared chat is for, until this page is
// closed. By the shared chat's invitation: whether it goes to her own agent
// instead of the chat's. By the chat it is written in: whether it is a task for
// every agent there (ChatShare/SharedTask.jsx).
function picks() {
  const picked = new Set()
  const listeners = new Set()
  return {
    has: id => picked.has(id),
    set(id, on) {
      if (picked.has(id) === !!on) return
      if (on) picked.add(id)
      else picked.delete(id)
      for (const listener of listeners) listener()
    },
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}

export const ownAgentPicks = picks()
export const togetherPicks = picks()
