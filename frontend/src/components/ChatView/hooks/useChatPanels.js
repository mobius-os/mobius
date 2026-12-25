import { useCallback, useState } from 'react'

const ALL_CLOSED = Object.freeze({})

/**
 * Which of the chat's on-request panels are open, by name: `inspector`,
 * `context`, `summary`, `changes`, `network` and `usage` (drawn by
 * ChatPanels.jsx). Each opens and closes on its own; `show` and `hide` keep
 * their identity for the chat view's lifetime.
 */
export default function useChatPanels() {
  const [open, setOpen] = useState(ALL_CLOSED)
  const show = useCallback(name => {
    setOpen(current => (current[name] ? current : { ...current, [name]: true }))
  }, [])
  const hide = useCallback(name => {
    setOpen(current => (current[name] ? { ...current, [name]: false } : current))
  }, [])
  return { open, show, hide }
}
