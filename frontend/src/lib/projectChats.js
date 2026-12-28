// A project's chat rows come from the project's own query, which is fetched
// when the project opens. The shell's chat list is the live source for the
// same chats: it learns the generated title, the first message, the running state
// and the last activity as they happen. Overlay those live facts so the project never shows a
// stale "New chat · Empty" while its agent is working.
export function liveProjectChat(row, liveRow) {
  if (!liveRow) return { ...row, running: !!row?.running }
  return {
    ...row,
    title: liveRow.title || row?.title || null,
    has_messages: !!(liveRow.has_messages || row?.has_messages),
    archived_at: liveRow.archived_at === undefined ? row?.archived_at : liveRow.archived_at,
    running: !!liveRow.running,
    activity_at: liveRow.activity_at || row?.activity_at,
  }
}

// Whether a project chat counts as one of its chats: an untouched blank is
// the project's New chat, not a conversation, unless the owner pinned it or
// left a message in it that is still to be sent.
export function projectChatIsListed(chat, pinnedChatIds = null) {
  return !!(chat?.has_messages || chat?.running || chat?.unsent || pinnedChatIds?.has(String(chat?.id)))
}

// A project's chats as its sidebar lists them, and the Projects list counts
// them: its rows with the shell's live facts over them (`liveChatById`, the
// shell's chat list by id), kept by `projectChatIsListed`.
export function listedProjectChats(rows, liveChatById = null, pinnedChatIds = null) {
  return (Array.isArray(rows) ? rows : [])
    .map(row => liveProjectChat(row, liveChatById?.get(String(row.id))))
    .filter(chat => projectChatIsListed(chat, pinnedChatIds))
}

// A project's chat rows, saying which new chats (useProjectNewChats) hold a
// message still to be sent, those not created yet included.
export function withUnsentChats(rows, sessions) {
  const waiting = [...sessions.values()].filter(session => session.submitted)
  const ids = new Set(waiting.map(session => session.chatId))
  const known = new Set(rows.map(row => String(row.id)))
  const creating = waiting.filter(session => !known.has(session.chatId)).map(session => ({
    id: session.chatId, title: session.options.title || null, has_messages: false, creating: true, activity_at: session.startedAt,
  }))
  return [...creating, ...rows].map(chat => (ids.has(String(chat.id)) ? { ...chat, unsent: true } : chat))
}

// The single status word shown under a project chat's title, or null.
export function projectChatStatus(chat) {
  if (chat?.unsent) return 'Not sent yet'
  if (chat?.running) return 'Working…'
  if (chat?.archived_at) return 'Archived'
  if (!chat?.has_messages) return 'Empty'
  return null
}

// A pane tab is narrow: name it for the conversation, not the project, so the
// title survives truncation. An untitled chat still says which project it is in.
export function projectChatTabLabel({ title, projectName } = {}) {
  if (title) return title
  return projectName ? `${projectName} · New chat` : 'New chat'
}

// A shared (confined) project keeps its chats in its agent room: their history
// holds what members wrote. Remove from project is offered only once the
// owner's collaboration view says the project is not confined.
export function projectChatActionsFor(chatActions, collaboration) {
  if (!chatActions || collaboration?.confined === false) return chatActions
  return { ...chatActions, onRemoveFromProject: undefined }
}
