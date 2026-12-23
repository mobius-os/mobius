/* A reply's one line (AssistantReply provides both, MsgContent draws them).
   ReplyFoldContext is what every row needs to fold its own steps: { open,
   live, headKey }, headKey naming the row that draws the line, null while
   nothing folds. ReplyFoldLineContext is the line's own: { open, toggle, plan }
   with foldFinishedReply's result. Apart, because the plan changes with every
   streamed update and finished rows must not redraw for it. */
import { createContext } from 'react'
export const ReplyFoldContext = createContext(null)
export const ReplyFoldLineContext = createContext(null)
// Asks a reply to open its line when a search match is only in a folded note:
// detail { terms }, and the reply sets detail.opened when it did.
export const REVEAL_FOLDED_EVENT = 'chat:reveal-folded'
