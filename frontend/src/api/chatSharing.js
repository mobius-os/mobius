/* Calls for shared chats, apart from api/client.js so they load with the
   screens that use them (the sharing sheet, the people line, the Shared
   tab's received part), not with the first paint. */
import { apiFetch } from './client.js'

// A chat shared with people by @handle or by a public read-only link
// (routes/chat_shares). Every owner call answers with the whole sheet.
export const chatShares = {
  sheet: chatId => apiFetch(`/chat-shares/${encodeURIComponent(chatId)}`),
  addPerson: (chatId, handle) => apiFetch(`/chat-shares/${encodeURIComponent(chatId)}/people`, {
    method: 'POST', body: JSON.stringify({ handle }),
  }),
  joinLink: (chatId, memberId) => apiFetch(
    `/chat-shares/${encodeURIComponent(chatId)}/people/${encodeURIComponent(memberId)}/join-link`,
    { method: 'POST' },
  ),
  removePerson: (chatId, memberId) => apiFetch(
    `/chat-shares/${encodeURIComponent(chatId)}/people/${encodeURIComponent(memberId)}`,
    { method: 'DELETE' },
  ),
  setLink: (chatId, on) => apiFetch(`/chat-shares/${encodeURIComponent(chatId)}/link`, {
    method: 'PUT', body: JSON.stringify({ on: !!on }),
  }),
  // The task its agents work on together (routes/shared_tasks). Guests may
  // read and stop it; only the owner answers for her agent.
  task: chatId => apiFetch(`/chats/${encodeURIComponent(chatId)}/shared-task`),
  stopTask: (chatId, id) => apiFetch(`/chats/${encodeURIComponent(chatId)}/shared-task/stop`, {
    method: 'POST', body: JSON.stringify({ id }),
  }),
  answerTask: (chatId, answer) => apiFetch(`/chats/${encodeURIComponent(chatId)}/shared-task/answer`, {
    method: 'POST', body: JSON.stringify(answer),
  }),
}

// Chats other people shared with the owner, received on this Möbius
// (routes/chat_invites). The guest pass stays on the server.
export const chatInvites = {
  list: () => apiFetch('/chat-invites'),
  accept: inviteId => apiFetch(`/chat-invites/${encodeURIComponent(inviteId)}/accept`, { method: 'POST' }),
  decline: inviteId => apiFetch(`/chat-invites/${encodeURIComponent(inviteId)}/decline`, { method: 'POST' }),
  leave: inviteId => apiFetch(`/chat-invites/${encodeURIComponent(inviteId)}`, { method: 'DELETE' }),
  // Where her own agent works for her in this chat (OwnAgent.jsx).
  agentChat: inviteId => apiFetch(`/chat-invites/${encodeURIComponent(inviteId)}/agent-chat`, { method: 'POST' }),
  // The task the agents there work on together: `op` look, answer or stop.
  sharedTask: (inviteId, op, more = {}) => apiFetch(`/chat-invites/${encodeURIComponent(inviteId)}/shared-task`, {
    method: 'POST', body: JSON.stringify({ op, ...more }),
  }),
  relay: inviteId => apiFetch(`/chat-invites/${encodeURIComponent(inviteId)}/relay`, { method: 'POST' }),
}
