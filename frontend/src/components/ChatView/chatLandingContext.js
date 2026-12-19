// The place a new chat opens in, when it has one (a project): what its
// greeting shows about it (ChatLandingGreeting). Null in the Möbius chat.
//   { mark, name, suggestions: [{ id, label, prompt }], primary: { label, onOpen } | null }
import { createContext } from 'react'

export const ChatLandingContext = createContext(null)
