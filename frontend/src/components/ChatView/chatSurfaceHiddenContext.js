// Whether this ChatView copy is off screen. The workspace keeps a copy of a
// chat mounted in each world (Standard and Builder), so the same card can be
// mounted twice. Only the copy on screen owns its unsent input; a hidden copy
// must neither write its stale state over that draft nor keep showing it once
// revealed (see QuestionCard).
import { createContext, useContext, useEffect } from 'react'

export const ChatSurfaceHiddenContext = createContext(false)

/** Closes what a chat opened over itself when the chat goes off screen, so it
 *  holds no key, request or Back step from whatever replaced the chat. */
export function useCloseWhenHidden(onClose) {
  const hidden = useContext(ChatSurfaceHiddenContext)
  useEffect(() => { if (hidden) onClose() }, [hidden, onClose])
}
