/* Ask the owner to confirm in Möbius's own dialog, mounted in the pane that
   asks (PaneHost.jsx), so a split workspace keeps its other panes usable.
   Returns [confirm, dialog]: render `dialog`, and `await confirm({ title,
   message, confirmLabel, tone })` resolves true only for the action. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import ConfirmDialog from '../ui/ConfirmDialog.jsx'
import { useOverlayHost } from '../ui/PaneHost.jsx'

export default function usePaneConfirm() {
  const layer = useOverlayHost()
  const [question, setQuestion] = useState(null)
  const open = useRef(null)
  const answer = useCallback(value => {
    const current = open.current
    open.current = null
    setQuestion(null)
    current?.resolve(value === true)
  }, [])
  // One question at a time: a new one cancels the one still open.
  const confirm = useCallback(next => new Promise(resolve => {
    open.current?.resolve(false)
    open.current = { ...next, resolve }
    setQuestion(open.current)
  }), [])
  useEffect(() => () => open.current?.resolve(false), [])
  const dialog = question && layer.host
    ? createPortal(<ConfirmDialog {...question} layer={layer} onAnswer={answer} />, layer.host)
    : null
  return [confirm, dialog]
}
