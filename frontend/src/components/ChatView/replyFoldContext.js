/* A reply's one line, shared with the rows it folds (AssistantReply provides
   it, MsgContent draws it): { open, toggle, plan } where plan is
   foldFinishedReply's result, null while nothing folds. */
import { createContext } from 'react'
export const ReplyFoldContext = createContext(null)
// Asks a reply to open its line when a search match is only in a folded note:
// detail { terms }, and the reply sets detail.opened when it did.
export const REVEAL_FOLDED_EVENT = 'chat:reveal-folded'
