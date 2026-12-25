// Adds text to this chat's message box, for what in a reply may offer some
// (a live block). Null where the reader cannot write. Only the owner sends.
import { createContext } from 'react'

export const DraftContext = createContext(null)
