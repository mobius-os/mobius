/* Opens a picture in the chat's one gallery (ChatPictures.jsx). Null outside a
 * chat's transcript, where a picture opens in a viewer of its own. */
import { createContext } from 'react'

export const OpenChatPictureContext = createContext(null)
