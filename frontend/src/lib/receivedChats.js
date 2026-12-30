// Chats other people shared with this Möbius by @handle (routes/chat_invites):
// invitations to answer, and accepted chats, which stay on their owner's
// Möbius and open here in a tab of their own (tabModel.receivedChatTab).
import { jsonOrThrow } from '../api/client.js'
import { chatInvites } from '../api/chatSharing.js'
import { receivedChatTabId } from '../components/Shell/tabModel.js'
import { confirmDialog } from './confirmDialog.js'

export const RECEIVED_CHATS_KEY = ['chat-invites']

// `chat_invites_changed` (Shell.jsx) says when to read it again.
export const receivedChatsQuery = {
  queryKey: RECEIVED_CHATS_KEY,
  queryFn: async () => jsonOrThrow(await chatInvites.list(), 'Shared chats:'),
  refetchOnWindowFocus: true,
  staleTime: 10_000,
}

export function receivedChatTitle(invite) {
  return invite?.chat_title || 'Shared chat'
}

// The accepted chats as the sidebar's rows: each named by its tab's id, so a
// row and its open tab share one identity.
export function receivedChatRows(data) {
  return (data?.shared_with_me || []).map(invite => ({
    id: receivedChatTabId(invite.id),
    name: receivedChatTitle(invite),
    from: invite.from_handle,
    activity_at: invite.activity_at || invite.received_at || null,
    invite,
  }))
}

// Leave a chat shared with this Möbius, asking first. False when the answer
// was no. The row goes at once: a read already under way must not bring it back.
export async function leaveReceivedChat(queryClient, invite) {
  const agreed = await confirmDialog({
    title: `Leave “${receivedChatTitle(invite)}”?`,
    message: `It goes from your lists. ${invite.from_handle} can invite you again.`,
    confirmLabel: 'Leave',
    tone: 'danger',
  })
  if (!agreed) return false
  const response = await chatInvites.leave(invite.id)
  // 404: it already left the list, from another screen.
  if (!response.ok && response.status !== 404) await jsonOrThrow(response, 'Leaving failed:')
  await queryClient.cancelQueries({ queryKey: RECEIVED_CHATS_KEY })
  queryClient.setQueryData(RECEIVED_CHATS_KEY, data => (data ? {
    ...data, shared_with_me: (data.shared_with_me || []).filter(({ id }) => id !== invite.id),
  } : data))
  return true
}
