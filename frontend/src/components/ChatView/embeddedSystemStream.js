/* When an embedded chat listens to the system stream, and when a runtime read
   may merge the server's queue into the view. Pure, so tests pin them. */

// Embedded chats have no Shell process stream. One listens only while an open
// Goal or an enabled limit park waits (and through its observed run), rather
// than holding one connection per retained app frame. A shared chat's guest
// listens whatever the chat is doing: other people write there, and a quiet
// chat must still show their messages (the stream pauses while the page is
// hidden and catches up when it shows again).
export function embeddedSystemStreamWanted({
  embedded, guestViewer, goalWaiting, limitParkArmed, runActive,
}) {
  return Boolean(embedded && (guestViewer || goalWaiting || limitParkArmed || runActive))
}

// A runtime read leaves the queue to the live turn's own writes while this
// view drives a turn. In a shared chat others queue too, and only this read
// brings their rows, so it merges then as well (rows this view is still
// sending are kept, an older list is ignored), except while a Stop settles
// the queue itself.
export function runtimeReadMergesQueue({ localAuthoritative, sharedChat, stopInFlight }) {
  return !localAuthoritative || Boolean(sharedChat && !stopInFlight)
}
