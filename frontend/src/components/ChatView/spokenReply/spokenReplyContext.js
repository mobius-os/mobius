/* How a chat brings an element of a spoken reply into view, or null where
   replies cannot be read aloud: an embedded chat's page may neither run nor
   keep a voice. The transcript owns its scroll position (useScrollMode), so an
   element's own scrollIntoView is undone by the next layout. */
import { createContext } from 'react'

export const SpokenReplyContext = createContext(null)
