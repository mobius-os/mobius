/* The transcript owns its scroll position (useScrollMode), so an element's own
   scrollIntoView is undone by the next layout. A part of a reply that grew on
   the owner's tap asks for its place through this instead. */
import { createContext } from 'react'

export const RevealInChatContext = createContext(null)
