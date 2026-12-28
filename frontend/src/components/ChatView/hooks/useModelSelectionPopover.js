import { useCallback, useEffect, useRef, useState } from 'react'


export default function useModelSelectionPopover(
  modelSelectionRequest,
  composerInputRef,
  hidden = false,
) {
  const [mode, setMode] = useState(null)
  // The menu does not wait open in a chat that went off screen.
  if (hidden && mode !== null) setMode(null)
  const setOpen = useCallback(open => setMode(open ? 'menu' : null), [])
  const wasInputFocusedRef = useRef(false)
  const handledRequestRef = useRef(modelSelectionRequest)

  useEffect(() => {
    if (!modelSelectionRequest || handledRequestRef.current === modelSelectionRequest) {
      return
    }
    handledRequestRef.current = modelSelectionRequest
    wasInputFocusedRef.current = document.activeElement === composerInputRef?.current
    setMode('model')
  }, [composerInputRef, modelSelectionRequest])

  return { open: mode !== null, selectingModel: mode === 'model', setOpen, wasInputFocusedRef }
}
