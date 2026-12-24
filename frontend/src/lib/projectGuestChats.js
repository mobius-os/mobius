// A project member's own chats and those others shared
// (routes/project_guest_chats on the project's owner Möbius). In a remote
// project these calls reach the host through this Möbius like every other
// project call (api/client.js `remoteProjectPath`).
import { api, jsonOrThrow, remoteProjectInvite } from '../api/client.js'

export function guestChatsKey(projectId) {
  return ['projects', 'guest-chats', String(projectId)]
}

export function guestChatsQuery(projectId) {
  return {
    queryKey: guestChatsKey(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.guestChats(projectId), 'Chats failed:'),
  }
}

// The chats members shared with the owner's project: she reads them, never
// writes in them, and never sees their private ones.
export function memberChatsKey(projectId) {
  return ['projects', 'member-chats', String(projectId)]
}

export function memberChatsQuery(projectId) {
  return {
    queryKey: memberChatsKey(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.memberChats(projectId), 'Shared chats failed:'),
  }
}

// In a remote project the member's runs are paid for by this Möbius's own
// subscription, so a new chat starts on this Möbius's model choice.
async function ownChoice(projectId) {
  if (!remoteProjectInvite(projectId)) return undefined
  const prefs = await jsonOrThrow(await api.owner.modelPrefs.get(), 'New chat failed:')
  const selected = prefs?.selected_agent
  return selected?.provider && selected?.model ? { provider: selected.provider, model: selected.model } : undefined
}

// The chat named `chatId`, created unless it is already the member's; without
// one, their newest blank chat, or a new one. A host from before New chat named
// its chats answers every call with that newest blank, whose id then wins.
export async function startGuestChat(projectId, chatId) {
  const choice = await ownChoice(projectId)
  const body = choice || chatId ? { ...choice, ...(chatId ? { id: chatId } : {}) } : undefined
  return jsonOrThrow(await api.projects.startGuestChat(projectId, body), 'New chat failed:')
}

// How a row of the list reads under its title.
export function guestChatByline(chat) {
  if (!chat.mine) return `${chat.author} · shared with the project`
  return chat.shared ? 'You · shared with the project' : 'You · only you see it'
}
