import { useCallback, useState } from 'react'

const ALL_CLOSED = Object.freeze({})

/**
 * Which of the chat's on-request panels are open, by name: `inspector`,
 * `context`, `summary`, `changes`, `network`, `usage` and `sharing` (drawn by
 * ChatPanels.jsx). Each opens and closes on its own; `show` and `hide` keep
 * their identity for the chat view's lifetime. A chat that goes off screen
 * closes them all: most hold the whole page inert, which would leave whatever
 * replaced the chat unable to use the header or the drawer.
 */
export default function useChatPanels(hidden = false) {
  const [open, setOpen] = useState(ALL_CLOSED)
  if (hidden && open !== ALL_CLOSED) setOpen(ALL_CLOSED)
  const show = useCallback(name => {
    setOpen(current => (current[name] ? current : { ...current, [name]: true }))
  }, [])
  const hide = useCallback(name => {
    setOpen(current => (current[name] ? { ...current, [name]: false } : current))
  }, [])
  return { open, show, hide }
}
