// The chat's reader, for what sits in a reply and has a frame or a size of its
// own (useScrollMode owns both answers):
// `whenYields(run)` runs a change of size nobody asked for once they are not
// scrolling or pressing, and returns how to call it off;
// `frameInput(input)` says they scroll or touch over a frame, whose own input
// the chat cannot hear.
// Outside a chat's transcript a change runs at once.
import { createContext } from 'react'

export const ChatReaderContext = createContext({ whenYields: run => { run(); return () => {} }, frameInput: () => {} })
