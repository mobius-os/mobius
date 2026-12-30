/* Who wrote each person's message in a shared chat, as the chat view shows it.

   The server stamps a stored user row with `_author: { role, handle, member }`
   from the signed-in session (routes/chat_shares; never from the client). A
   row nobody in the chat wrote carries its own mark instead (`senderOf`).
   Rows from before the chat was shared carry neither and are the owner's.
   `viewer` is who is looking: `{ role: 'owner' }` in the owner's own Möbius,
   `{ role: 'guest', handle }` in a guest's chat-only session. */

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
 * role=user are not people). Returns `{ several, ownerHandle, handles }`:
 * `several` once anyone but the owner has written, even when the loaded rows
 * are all one guest's; the owner's @handle when any owner row is stamped; and
 * every handle seen, owner's first.
 */
export function chatPeople(messages, isPersonRow) {
  let several = false
  let ownerHandle = ''
  const guests = new Map()
  for (const message of messages || []) {
    if (!isPersonRow(message)) continue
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
 * row nobody in the chat wrote. Each is '' when there is none.
 */
export function messageAuthorship(message, viewer = OWNER_VIEWER, ownerHandle = '') {
  const sender = senderOf(message)
  if (sender) return { own: false, handle: '', label: sender }
  const stamp = stampOf(message)
  const role = stamp?.role || 'owner'
  const handle = stamp?.handle || (role === 'owner' ? ownerHandle : '')
  const own = role === 'owner'
    ? viewer?.role !== 'guest'
    : viewer?.role === 'guest' && !!handle
      && handle.toLowerCase() === String(viewer.handle || '').toLowerCase()
  return { own, handle: own ? '' : handle, label: '' }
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
    const own = !stamp || (stamp.role === 'guest' && !!stamp.handle
      && stamp.handle.toLowerCase() === String(viewer.handle || '').toLowerCase())
    return { label: own ? '' : stamp.handle, mayEdit: own, mayCancel: own }
  }
  const guestRow = stamp?.role === 'guest'
  return { label: guestRow ? stamp.handle : '', mayEdit: !guestRow, mayCancel: true }
}
