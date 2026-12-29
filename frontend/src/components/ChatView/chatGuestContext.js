// Whether this chat is open for a shared chat's guest. What only the owner may
// answer (an approval, a key, a secret to enter) is drawn for a guest but never
// offered.
import { createContext } from 'react'

export const ChatGuestContext = createContext(false)
