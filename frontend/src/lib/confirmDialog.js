/* Ask the owner to confirm something in Möbius's own dialog instead of the
   browser's confirm box. Resolves true for the action, false for Cancel,
   Escape or a press outside the card. The dialog mounts its own root on
   first use, so it works on every page that draws Projects, not only the shell. */
import { createElement } from 'react'
import { createRoot } from 'react-dom/client'
import ConfirmDialog from '../components/ui/ConfirmDialog.jsx'

let root = null
let pending = null

export function confirmDialog({ title, message, points, details, confirmLabel, cancelLabel, tone } = {}) {
  if (typeof document === 'undefined') return Promise.resolve(false)
  if (!root) {
    const host = document.createElement('div')
    host.className = 'confirm-dialog__host'
    document.body.appendChild(host)
    root = createRoot(host)
  }
  // One question at a time: a new question cancels one still open.
  pending?.(false)
  return new Promise(resolve => {
    const answer = value => {
      if (pending !== answer) return
      pending = null
      root.render(null)
      resolve(value)
    }
    pending = answer
    root.render(createElement(ConfirmDialog, { title, message, points, details, confirmLabel, cancelLabel, tone, onAnswer: answer }))
  })
}

// Withdraw the question still open, as if cancelled: for a page whose subject
// went away while it was asking (a session that ended under it).
export function cancelConfirmDialog() {
  pending?.(false)
}
