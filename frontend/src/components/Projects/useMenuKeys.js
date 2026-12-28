/* The keyboard in a small menu (rows with role="menuitem…"): opening it puts
   focus on its first row, arrows, Home and End move between rows, and Escape
   or Tab closes it and gives focus back to the button that opened it. A row
   that stops being available under focus hands it to the nearest one that is. */
import { useCallback, useLayoutEffect, useRef } from 'react'

const ROWS = '[role^="menuitem"]:not(:disabled)'
const STEPS = { ArrowDown: 1, ArrowUp: -1 }

export default function useMenuKeys(open, close) {
  const menuRef = useRef(null)
  const openerRef = useRef(null)
  useLayoutEffect(() => {
    if (!open) return undefined
    openerRef.current = document.activeElement
    menuRef.current?.querySelector(ROWS)?.focus({ preventScroll: true })
    // However it closes, focus that was in it is not left on nothing.
    const menu = menuRef.current
    return () => {
      if (!menu?.contains(document.activeElement) && document.activeElement !== document.body) return
      if (openerRef.current?.isConnected) openerRef.current.focus({ preventScroll: true })
    }
  }, [open])
  // After any change to the rows. The browser leaves focus on nothing once the
  // focused row is disabled or gone, out of the menu's own keys.
  useLayoutEffect(() => {
    const menu = open && menuRef.current
    if (!menu) return
    const all = [...menu.querySelectorAll('[role^="menuitem"]')]
    const active = document.activeElement
    if (active.matches(ROWS) || (active !== document.body && !menu.contains(active))) return
    const at = all.indexOf(active)
    const near = all.findLast((row, index) => index < at && row.matches(ROWS)) || menu.querySelector(ROWS)
    near?.focus({ preventScroll: true })
  })
  const onKeyDown = useCallback(event => {
    if (event.key === 'Escape' || event.key === 'Tab') {
      event.preventDefault()
      event.stopPropagation()
      close()
      return
    }
    const rows = [...menuRef.current.querySelectorAll(ROWS)]
    const at = rows.indexOf(document.activeElement)
    const next = event.key === 'Home' ? 0
      : event.key === 'End' ? rows.length - 1
        : event.key in STEPS ? (at + STEPS[event.key] + rows.length) % rows.length
          : -1
    if (!rows[next]) return
    event.preventDefault()
    rows[next].focus()
  }, [close])
  return { menuRef, onKeyDown }
}
