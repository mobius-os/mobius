/* A small popover's dismissal: the shell's outside-pointer and app-frame focus
   rule (useContextMenuOutsideDismiss), plus Escape. `close` should be stable. */
import { useEffect } from 'react'
import useContextMenuOutsideDismiss from '../../hooks/useContextMenuOutsideDismiss.js'

export default function usePopoverDismiss(open, rootRef, close) {
  useContextMenuOutsideDismiss({ open, menuRef: rootRef, onDismiss: close })
  useEffect(() => {
    if (!open) return undefined
    const onKey = event => { if (event.key === 'Escape') close() }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, close])
}
