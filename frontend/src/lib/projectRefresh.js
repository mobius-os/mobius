// Reading a project's screens again after a change. The shell starts with this;
// the change stream a member follows is in projectLive.js, outside the shell's
// first download (scripts/check-bundle-budget.mjs).
import { projectQueries } from '../hooks/queries.js'
import { guestChatsKey, memberChatsKey } from './projectGuestChats.js'

// Read again, so that the read that lands starts after what was observed.
// TanStack would reuse a read already in flight that has no data yet, and
// that read may have taken its snapshot before the change: it is cancelled
// and started over instead. Hints that arrive while one of these reads is in
// flight do not cancel it (a steady stream of them would keep any read from
// ever landing): they wait for it and then share one more read, which starts
// after all of them.
const rereads = new WeakMap()

export function readAfter(queryClient, filter) {
  let running = rereads.get(queryClient)
  if (!running) rereads.set(queryClient, running = new Map())
  const key = JSON.stringify([filter.queryKey, !!filter.exact])
  const current = running.get(key)
  if (current) { current.again = true; return }
  const read = { again: false }
  running.set(key, read)
  void queryClient.cancelQueries(filter)
    .then(() => queryClient.invalidateQueries(filter))
    .finally(() => {
      running.delete(key)
      if (read.again) readAfter(queryClient, filter)
    })
}

function topicFilters(id, topic) {
  if (topic === 'chats') {
    return [
      { queryKey: guestChatsKey(id) },
      { queryKey: memberChatsKey(id) },
      { queryKey: projectQueries.keys.chats(id), exact: true },
    ]
  }
  if (topic === 'members') return [{ queryKey: ['projects', 'collaboration', id] }]
  if (topic === 'history') return [{ queryKey: ['projects', 'history', id] }]
  if (topic === 'results') return [{ queryKey: projectQueries.keys.artifacts(id) }]
  return []
}

// Read again what `topics` name (backend project_feed.TOPICS).
export function refreshProjectTopics(queryClient, projectId, topics) {
  const id = String(projectId)
  for (const topic of Array.isArray(topics) ? topics : []) {
    for (const filter of topicFilters(id, topic)) readAfter(queryClient, filter)
  }
}

// Knowledge files and their manifest are project files too: after anyone's
// change, an open Knowledge editor shows it (a draft stays on the revision it
// was typed on, and its Save combines the two). The owner's
// change events (Shell) and a member's change stream both call this.
export function refreshProjectKnowledge(queryClient, projectId) {
  const id = String(projectId)
  readAfter(queryClient, { queryKey: ['projects', 'knowledge-file', id] })
  readAfter(queryClient, { queryKey: ['projects', 'knowledge', id] })
}
