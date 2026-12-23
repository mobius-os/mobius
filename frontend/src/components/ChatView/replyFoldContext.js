/* A finished reply's one line, shared with the rows it folds (AssistantReply
   provides it, MsgContent draws it): { open, toggle, headKey, label }. */
import { createContext } from 'react'
export const ReplyFoldContext = createContext(null)
