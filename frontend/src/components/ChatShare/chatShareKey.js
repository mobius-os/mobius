/* The query key of a chat's sharing sheet, on its own so the chat view's
   people line can share the cached sheet without loading the sheet's words. */
export const chatShareKey = chatId => ['chat-shares', String(chatId)]
