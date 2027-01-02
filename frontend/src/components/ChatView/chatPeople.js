/* Who wrote each person's message in a shared chat, as the chat view shows it.

   The server stamps a stored user row with `_author: { role, handle, member }`
   from the signed-in session (routes/chat_shares; never from the client). A
   row nobody in the chat wrote carries its own mark instead (`senderOf`), and
   one a guest's own agent wrote (`isGuestAgentMessage`) is that agent's.
   Rows from before the chat was shared carry neither and are the owner's.
   `viewer` is who is looking: `{ role: 'owner' }` in the owner's own Möbius,
   `{ role: 'guest', handle }` in a guest's chat-only session. */

import { isGuestAgentNote, isGuestSideMessage } from './msgText.js'

export const OWNER_VIEWER = Object.freeze({ role: 'owner', handle: '' })

/** The author mark for a row the viewer just wrote, before the server's own
 * stamp comes back. An unmarked row is the owner's, so without it a guest's
 * message starts out on the owner's side. The owner's need no mark. */
export function authorMark(viewer = OWNER_VIEWER) {
  return viewer?.role === 'guest' ? { _author: { role: 'guest', handle: viewer.handle || '' } } : {}
}

function stampOf(message) {
  const author = message?._author
  if (!author || typeof author !== 'object') return null
  const role = author.role === 'guest' ? 'guest' : author.role === 'owner' ? 'owner' : null
  if (!role) return null
  return { role, handle: typeof author.handle === 'string' ? author.handle : '' }
}

// Who sent a row that nobody in the chat wrote, named as on the public page
// (chat_public_view.py), or ''.
function senderOf(message) {
  if (stampOf(message)) return ''
  if (message?._agent_input) return 'Another agent'
  if (message?._initiated_by_app_id != null) return 'An app'
  if (message?._browser_grant_id != null) return 'A guest in a shared browser'
  return ''
}

// One person's identity across rows: every owner row is one person, stamped
// or not; a guest is their handle.
function personKey(stamp) {
  return !stamp || stamp.role === 'owner' ? 'owner' : `guest:${stamp.handle.toLowerCase()}`
}

/**
 * The people who wrote in this chat, from its person-written rows
 * (`isPersonRow` says which rows those are; product rows that keep
 * role=user are not people) and from what guests and their own agents said.
 * Returns `{ several, ownerHandle, handles }`:
 * `several` once anyone but the owner has written, even when the loaded rows
 * are all one guest's; the owner's @handle when any owner row is stamped; and
 * every handle seen, owner's first.
 */
export function chatPeople(messages, isPersonRow) {
  let several = false
  let ownerHandle = ''
  const guests = new Map()
  for (const message of messages || []) {
    if (!isPersonRow(message) && !isGuestSideMessage(message)) continue
    const stamp = stampOf(message)
    if (stamp?.role === 'guest') several = true
    if (stamp?.role === 'owner' && stamp.handle && !ownerHandle) ownerHandle = stamp.handle
    if (stamp?.role === 'guest' && stamp.handle) guests.set(personKey(stamp), stamp.handle)
  }
  return {
    several,
    ownerHandle,
    handles: [...(ownerHandle ? [ownerHandle] : []), ...guests.values()],
  }
}

/**
 * How one person's row reads for `viewer`: `{ own, handle, label }`. `own`
 * keeps it on the right as one's own, unnamed; anyone else's sits on the left.
 * `handle` is whose picture goes beside it (the owner's unstamped rows borrow
 * the handle a stamped owner row carries), and `label` names the sender of a
 * row nobody in the chat wrote, a guest's own agent, or whom a guest's words
 * were for when that was their own agent. Each is '' when there is none.
 */
export function messageAuthorship(message, viewer = OWNER_VIEWER, ownerHandle = '') {
  const sender = senderOf(message)
  if (sender) return { own: false, handle: '', label: sender }
  const stamp = stampOf(message)
  if (message?.kind === 'guest_agent' || isGuestAgentNote(message)) {
    const yours = isViewer(stamp?.handle, viewer)
    const label = isGuestAgentNote(message)
      ? `Notes from ${yours ? 'your' : `${stamp?.handle || 'a guest'}’s`} agent`
      : `${yours ? 'Your' : `${stamp?.handle || 'A guest'}’s`} agent`
    return { own: false, handle: '', label }
  }
  const ask = message?.kind === 'guest_ask'
  const role = stamp?.role || 'owner'
  const handle = stamp?.handle || (role === 'owner' ? ownerHandle : '')
  const own = role === 'owner' ? viewer?.role !== 'guest' : isViewer(handle, viewer)
  if (ask) return { own, handle: '', label: own ? 'To your agent' : `${handle || 'A guest'} to their agent` }
  return { own, handle: own ? '' : handle, label: '' }
}

/** Whether the note at `index` goes on right after another by the same guest's
 * agent: they read as one list under one name. */
export function continuesNotes(messages, index) {
  const before = messages.slice(0, index).findLast(message => !message.hidden)
  return isGuestAgentNote(messages[index]) && isGuestAgentNote(before)
    && stampOf(before)?.handle === stampOf(messages[index])?.handle
}

const isViewer = (handle, viewer) => viewer?.role === 'guest' && !!handle
  && handle.toLowerCase() === String(viewer.handle || '').toLowerCase()

/** Whether `viewer` may answer a question that is `person`'s to answer, the
 * server's `for`: `{ role: 'owner' | 'guest', handle }` names one person,
 * `anyone` (or none, outside a shared chat) nobody. The server decides
 * (owner_input_requests.may_answer); this only offers what it would take. */
export function mayAnswer(person, viewer = OWNER_VIEWER) {
  if (person?.role === 'guest') return isViewer(person.handle, viewer)
  return person?.role !== 'owner' || viewer?.role !== 'guest'
}

/** Who a question is for, as `viewer` reads it, or '' outside a shared chat. */
export function forLabel(person, viewer = OWNER_VIEWER) {
  if (!person) return ''
  if (person.role === 'anyone') return 'For anyone'
  return mayAnswer(person, viewer) ? 'For you' : `For ${person.handle || 'the owner'}`
}

/** Who gave an answer's record its answer, as `viewer` reads it: a guest by
 * the record's `author`, else the owner; '' for an app's or an agent's (`by`). */
export function answeredLabel({ author, by } = {}, viewer = OWNER_VIEWER) {
  if (author) return isViewer(author, viewer) ? 'You answered' : `${author} answered`
  if (by) return ''
  return viewer?.role === 'guest' ? `${viewer.ownerHandle || 'The owner'} answered` : 'You answered'
}

/** Whether two rows come from the same person or sender, so they may share one bubble. */
export function samePerson(a, b) {
  return senderOf(a) === senderOf(b) && personKey(stampOf(a)) === personKey(stampOf(b))
}

/**
 * What `viewer` may do with one queued row, and whose it is: `{ label,
 * mayEdit, mayCancel }`. The server decides (chat_authors.may_change_queued);
 * this only offers what it would allow. A guest changes
 * only their own rows (an unstamped row in their view is their own, not yet
 * read back). The owner removes any row but edits only rows that are not
 * another person's words (chat_authors.may_edit_queued). `label` names
 * someone else's row.
 */
export function queuedAuthorship(message, viewer = OWNER_VIEWER) {
  const stamp = stampOf(message)
  if (viewer?.role === 'guest') {
    const sender = senderOf(message)
    if (sender) return { label: sender, mayEdit: false, mayCancel: false }
    const own = !stamp || (stamp.role === 'guest' && isViewer(stamp.handle, viewer))
    return { label: own ? '' : stamp.handle, mayEdit: own, mayCancel: own }
  }
  const guestRow = stamp?.role === 'guest'
  return { label: guestRow ? stamp.handle : '', mayEdit: !guestRow, mayCancel: true }
}
